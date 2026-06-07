/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./pages/**/*.{js,jsx,ts,tsx}",
    "./components/**/*.{js,jsx,ts,tsx}"
  ],
  theme: {
    extend: {
      fontFamily: {
        sans: ['var(--font-sans)', 'sans-serif'],
        mono: ['var(--font-mono)', 'monospace']
      },
      colors: {
        primary: {
          DEFAULT: '#3b82f6', // blue-500
          dark: '#1e3a8a',    // blue-900
          light: '#bfdbfe'    // blue-200
        },
        danger: {
          DEFAULT: '#ef4444', // red-500
          dark: '#991b1b',    // red-800
          light: '#fecaca'    // red-200
        }
      },
      borderRadius: {
        '2xl': '1rem'
      }
    }
  },
  plugins: []
};
