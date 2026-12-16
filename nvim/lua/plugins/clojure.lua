return {
  {
    "Olical/conjure",
    ft = { "clojure" },
    lazy = true,
    init = function()
      vim.g["conjure#mapping#doc_word"] = "K"
      vim.g["conjure#log#treesitter"] = false
      vim.g["conjure#log#hud#open_when"] = "log-win-not-visible"
      vim.g["conjure#log#jump_to_latest#enabled"] = true
      vim.g["conjure#log#jump_to_latest#cursor_scroll_position"] = "last"

      vim.api.nvim_create_user_command("Cdoc", function(opts)
        local ctx = require("conjure.extract").context() or "user"
        local log = require("conjure.log")
        local server = require("conjure.client.clojure.nrepl.server")
        local action = require("conjure.client.clojure.nrepl.action")

        local log_win = nil
        for _, win in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
          local buf_name = vim.api.nvim_buf_get_name(vim.api.nvim_win_get_buf(win))
          if win ~= log.state.hud.id and buf_name:match("conjure%-log%-") then
            log_win = win
            break
          end
        end
        if log_win then
          vim.api.nvim_set_current_win(log_win)
        else
          log["close-hud"]()
          log.vsplit()
        end
        local target_win = vim.api.nvim_get_current_win()

        local function scroll_to_entry_top(start_line)
          vim.schedule(function()
            if vim.api.nvim_win_is_valid(target_win) then
              pcall(vim.api.nvim_win_set_cursor, target_win, { start_line, 0 })
              vim.api.nvim_win_call(target_win, function()
                vim.cmd("normal! zt")
              end)
            end
          end)
        end

        server.send({ op = "doc", sym = opts.args, ns = ctx }, function(msg)
          if msg.doc then
            local out = {}
            local in_examples = false
            for _, line in ipairs(vim.split(msg.doc, "\n", { plain = true })) do
              if line:match("^== ") then
                in_examples = true
                table.insert(out, ";; " .. line)
              elseif not in_examples then
                table.insert(out, line == "" and ";;" or (";; " .. line))
              elseif line:match("^= ") then
                table.insert(out, ";; " .. line)
              else
                table.insert(out, line)
              end
            end
            local buf = vim.api.nvim_win_get_buf(target_win)
            local start_line = vim.api.nvim_buf_line_count(buf) + 2
            log.append(out, { ["break?"] = true })
            scroll_to_entry_top(start_line)
          elseif msg.status and (msg.status["unknown-op"] or vim.tbl_contains(msg.status, "unknown-op")) then
            local buf = vim.api.nvim_win_get_buf(target_win)
            local start_line = vim.api.nvim_buf_line_count(buf) + 2
            action["doc-str"]({
              code = opts.args,
              context = ctx,
              ["on-result"] = function()
                scroll_to_entry_top(start_line)
              end,
            })
          end
        end)
      end, {
        nargs = 1,
        complete = function(arg_lead)
          local ok, eval = pcall(require, "conjure.eval")
          if not ok then
            return {}
          end
          local items = eval["completions-sync"](arg_lead) or {}
          return vim.tbl_map(function(item)
            return type(item) == "table" and item.word or item
          end, items)
        end,
        desc = "Open Clojure documentation in Conjure log split",
      })
      vim.cmd([[cnoreabbrev <expr> cdoc (getcmdtype() == ':' && getcmdline() == 'cdoc') ? 'Cdoc' : 'cdoc']])

      vim.api.nvim_create_autocmd("LspAttach", {
        callback = function(args)
          if vim.api.nvim_buf_get_name(args.buf):match("conjure%-log%-") then
            vim.diagnostic.enable(false, { bufnr = args.buf })
            vim.schedule(function()
              if vim.api.nvim_buf_is_valid(args.buf) then
                vim.lsp.buf_detach_client(args.buf, args.data.client_id)
                vim.diagnostic.reset(nil, args.buf)
              end
            end)
          end
        end,
      })
      vim.api.nvim_create_autocmd("FileType", {
        pattern = "clojure",
        callback = function(args)
          vim.bo[args.buf].commentstring = ";; %s"
          if vim.api.nvim_buf_get_name(args.buf):match("conjure%-log%-") then
            vim.schedule(function()
              if vim.api.nvim_buf_is_valid(args.buf) then
                vim.b[args.buf].parinfer_enabled = false
              end
            end)
          end
          vim.keymap.set("n", "<localleader>enb", function()
            require("conjure.log")["reset-soft"]()
            require("conjure.eval")["buf"]()
          end, { buffer = args.buf, desc = "Clear Conjure log and evaluate buffer" })
          vim.keymap.set("n", "<leader>tp", function()
            vim.cmd("ParinferToggle")
            vim.notify("Parinfer: " .. (vim.b.parinfer_enabled and "ON" or "OFF"))
          end, { buffer = args.buf, desc = "Toggle Parinfer" })
        end,
      })
    end,
  },
  {
    "gpanders/nvim-parinfer",
    ft = { "clojure" },
  },
  {
    "julienvincent/nvim-paredit",
    ft = { "clojure" },
    config = function()
      local keys = vim.deepcopy(require("nvim-paredit.defaults").default_keys)
      for _, mapping in pairs(keys) do
        local modes = mapping.mode or { "n", "x" }
        mapping.mode = vim.tbl_filter(function(mode)
          return mode ~= "x" and mode ~= "v"
        end, modes)
      end
      require("nvim-paredit").setup({ keys = keys })
    end,
  },
  {
    "HiPhish/rainbow-delimiters.nvim",
    ft = { "clojure" },
  },
}
