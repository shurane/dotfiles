return {
  {
    "Olical/conjure",
    ft = { "clojure" },
    lazy = true,
    init = function()
      vim.api.nvim_create_autocmd("LspAttach", {
        callback = function(args)
          if vim.api.nvim_buf_get_name(args.buf):match("conjure%-log%-") then
            vim.diagnostic.enable(false, { bufnr = args.buf })
          end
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
