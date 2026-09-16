/** @type {import('tailwindcss').Config} */
export default {
  content: [
    "./index.html",
    "./src/**/*.{js,ts,jsx,tsx}",
  ],
  theme: {
    extend: {
      colors: {
        surface: {
          base: '#0f1117',
          DEFAULT: '#161923',
          elevated: '#1c2030',
          overlay: '#232838',
        },
        border: {
          subtle: '#2a2f42',
          DEFAULT: '#333952',
          hover: '#4a5278',
        },
        accent: {
          DEFAULT: '#3b82f6',
          glow: 'rgba(59, 130, 246, 0.15)',
        },
        gray: {
          750: '#2a2f42',
          850: '#1c2030',
        },
      },
      boxShadow: {
        glow: '0 0 20px rgba(59, 130, 246, 0.1)',
        'glow-sm': '0 0 10px rgba(59, 130, 246, 0.08)',
        'glow-green': '0 0 12px rgba(34, 197, 94, 0.15)',
        'glow-red': '0 0 12px rgba(239, 68, 68, 0.15)',
        card: '0 4px 24px rgba(0, 0, 0, 0.3)',
        'card-hover': '0 8px 32px rgba(0, 0, 0, 0.4)',
      },
      animation: {
        'fade-in': 'fadeIn 0.2s ease-out',
        'slide-up': 'slideUp 0.25s ease-out',
        'scale-in': 'scaleIn 0.2s ease-out',
      },
      keyframes: {
        fadeIn: {
          '0%': { opacity: '0' },
          '100%': { opacity: '1' },
        },
        slideUp: {
          '0%': { opacity: '0', transform: 'translateY(12px)' },
          '100%': { opacity: '1', transform: 'translateY(0)' },
        },
        scaleIn: {
          '0%': { opacity: '0', transform: 'scale(0.95)' },
          '100%': { opacity: '1', transform: 'scale(1)' },
        },
      },
    },
  },
  plugins: [],
}
