/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ['./templates/**/*.html', './static/js/**/*.js', './apps/**/*.py'],
  // Runtime-assembled picker tone classes — safelist so they survive purge.
  safelist: [
    // Added from JS (status-picker.js); the select picker cannot work without it.
    'select-picker__native',
    {
      pattern: /^status-picker__(dot|badge|trigger)--(zinc|sky|cyan|indigo|violet|emerald|rose|amber)$/,
      variants: ['dark'],
    },
  ],
  darkMode: 'class',
  theme: {
    extend: {
      fontFamily: {
        sans: ['Plus Jakarta Sans', 'system-ui', 'sans-serif'],
      },
      colors: {
        brand: {
          blue: '#4F46E5',
          'blue-dark': '#3730A3',
          'blue-light': '#818CF8',
          red: '#EF4444',
        },
        // Brand "ink" — a warm near-black scale (replaces the generic indigo).
        primary: {
          // One step off white, so a primary-50 chip or tint reads on a white card.
          50: '#f4f3f1',
          100: '#efedeb',
          200: '#e7e5e4',
          300: '#d6d3d1',
          400: '#a8a29e',
          500: '#78716c',
          600: '#292524',
          700: '#1c1917',
          800: '#171311',
          900: '#0c0a09',
          // Templates already reference primary-950 (dark: chip/hover tints). Without
          // it those dark variants generate nothing and fall back to the near-white
          // primary-50, giving pale-on-pale chips in dark mode.
          950: '#050403',
        },
        dark: {
          50: '#fafafa',
          100: '#f4f4f5',
          200: '#e4e4e7',
          300: '#d4d4d8',
          400: '#a1a1aa',
          500: '#71717a',
          600: '#52525b',
          700: '#3f3f46',
          800: '#27272a',
          900: '#18181b',
          950: '#09090b',
        },
      },
      boxShadow: {
        'xs': '0 1px 2px rgba(0,0,0,.04)',
        'soft': '0 1px 2px rgba(0,0,0,.03), 0 1px 6px -1px rgba(0,0,0,.04)',
        'soft-dark': '0 1px 2px rgba(0,0,0,.12), 0 2px 8px -2px rgba(0,0,0,.2)',
        'card': '0 1px 3px rgba(0,0,0,.04), 0 1px 2px rgba(0,0,0,.02)',
        'card-dark': '0 1px 3px rgba(0,0,0,.2), 0 1px 2px rgba(0,0,0,.12)',
        'elevated': '0 2px 8px -2px rgba(0,0,0,.06), 0 8px 24px -6px rgba(0,0,0,.08)',
        'elevated-dark': '0 2px 8px -2px rgba(0,0,0,.2), 0 8px 24px -6px rgba(0,0,0,.35)',
        'overlay': '0 8px 30px -4px rgba(0,0,0,.12), 0 2px 6px -2px rgba(0,0,0,.06)',
        'overlay-dark': '0 8px 30px -4px rgba(0,0,0,.45), 0 2px 6px -2px rgba(0,0,0,.25)',
        'inner-glow': 'inset 0 1px 0 rgba(255,255,255,.04)',
      },
      borderRadius: {
        '2xl': '1rem',
        '3xl': '1.25rem',
        '4xl': '1.5rem',
      },
      transitionTimingFunction: {
        'smooth': 'cubic-bezier(0.22, 1, 0.36, 1)',
        'spring': 'cubic-bezier(0.175, 0.885, 0.32, 1.275)',
      },
      backgroundImage: {
        'gradient-radial': 'radial-gradient(var(--tw-gradient-stops))',
        'shimmer': 'linear-gradient(110deg, transparent 33%, rgba(255,255,255,.03) 50%, transparent 67%)',
      },
    },
  },
  plugins: [],
};
