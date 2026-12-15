return {
  {
    "nvim-treesitter/nvim-treesitter",
    branch = "main",
    build = ":TSUpdate",
    event = { "BufReadPost", "BufNewFile" },
    cmd = { "TSInstall", "TSUpdate", "TSUninstall", "TSInstallFromGrammar", "TSLog" },
    config = function()
      require("nvim-treesitter").setup()
      vim.treesitter.language.register("json", "jsonc")
      require("nvim-treesitter").install({
        -- "java",
        -- "rust",
        "cpp",
        "python",
        "javascript",
        "typescript",
        "tsx",
        "json",
        "bash",
        "markdown",
        "markdown_inline",
        "vim",
        "lua",
        "clojure",
      })
      vim.api.nvim_create_autocmd("FileType", {
        callback = function(args)
          if vim.api.nvim_buf_get_name(args.buf):match("conjure%-log%-") then
            return
          end
          local ok = pcall(vim.treesitter.start, args.buf)
          local lang = vim.treesitter.language.get_lang(args.match) or args.match
          -- Only override built-in indentexpr if treesitter actually provides an indents.scm query (e.g. clojure does not)
          if ok and vim.treesitter.query.get(lang, "indents") then
            vim.bo[args.buf].indentexpr = "v:lua.require'nvim-treesitter'.indentexpr()"
          end
        end,
      })
    end,
  },
}
