// Builds the incident board into a single HTML file, with its JavaScript inlined:
// the host renders it in a sandboxed iframe that loads nothing from outside.
import { defineConfig } from "vite";
import { viteSingleFile } from "vite-plugin-singlefile";

export default defineConfig({
  plugins: [viteSingleFile()],
  input: "board.html",
  build: {
    // Straight into the Python package, next to the module that serves it.
    outDir: "../src/flarepost/apps",
    // That folder holds Python code: never let Vite empty it.
    emptyOutDir: false,
  },
});