// Build command: see the top of scripts/generate_site.py
module.exports = {
    content: ['./scripts/generate_site.py'],
    // Class names that the generator puts together from a color, see CHANGE_GROUPS
    safelist: ['green', 'red', 'blue', 'gray', 'amber'].flatMap(c => [`text-${c}-700`, `bg-${c}-500`, `bg-${c}-50`]),
    theme: {
        extend: {
            colors: {
                brand: {
                    50: '#ecfeff', 100: '#cffafe', 200: '#a5f3fc', 300: '#67e8f9', 400: '#22d3ee',
                    500: '#06b6d4', 600: '#0891b2', 700: '#0e7490', 800: '#155e75', 900: '#164e63'
                },
                dark: { 900: '#0d1b2a', 800: '#1b2838', 700: '#2a3f54' }
            }
        }
    }
};
