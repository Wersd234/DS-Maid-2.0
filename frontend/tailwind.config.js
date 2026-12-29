/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        abyss: "#0f1b33",
        sea: "#162747",
        gold: "#d4af6a",
        cream: "#f4efe6",
      },
    },
  },
  plugins: [],
};
