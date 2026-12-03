return {
  {
    "Olical/conjure",
    ft = { "clojure" },
    lazy = true,
    init = function()
      vim.g["conjure#log#hud#open_when"] = "log-win-not-visible"
      vim.g["conjure#log#jump_to_latest#enabled"] = true
      vim.g["conjure#log#jump_to_latest#cursor_scroll_position"] = "last"
      vim.api.nvim_create_autocmd("LspAttach", {
        callback = function(args)
          if vim.api.nvim_buf_get_name(args.buf):match("conjure%-log%-") then
            vim.diagnostic.enable(false, { bufnr = args.buf })
          end
        end,
      })
      vim.api.nvim_create_autocmd("FileType", {
        pattern = "clojure",
        callback = function(args)
          vim.keymap.set("n", "<localleader>enb", function()
            require("conjure.log")["reset-soft"]()
            require("conjure.eval")["buf"]()
          end, { buffer = args.buf, desc = "Clear Conjure log and evaluate buffer" })
        end,
      })
    end,
  },
  {
    "julienvincent/nvim-paredit",
    ft = { "clojure" },
    config = function()
      require("nvim-paredit").setup()
    end,
  },
  {
    "HiPhish/rainbow-delimiters.nvim",
    ft = { "clojure" },
  },
}
