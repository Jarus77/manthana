import { defineConfig } from "astro/config";
import tailwindcss from "@tailwindcss/vite";

export default defineConfig({
  site: "https://latentspaces.in",
  output: "static",
  vite: { plugins: [tailwindcss()] },
});
