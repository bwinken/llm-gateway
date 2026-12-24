// Tailwind settings for the web pages. scripts/build_css.sh reads this file and
// writes app/static/css/tailwind.css, the one stylesheet base.html loads.
// How to rebuild after changing a template: docs/frontend-build.md.
module.exports = {
  // Every utility gets !important, as the pages always had (they were built
  // in the browser with this setting before): page <style> blocks must not
  // win over a class written on the element.
  important: true,
  // Where Tailwind looks for class names. Only these files are read, and a
  // class name must appear in them whole: 'text-' + colour is never found.
  // Paths are relative to this file, wherever the build is run from.
  content: {
    relative: true,
    files: ['../app/templates/**/*.html', '../app/static/js/**/*.js'],
  },
  theme: {
    extend: {
      fontFamily: {
        sans: ['Roboto', 'system-ui', '"Noto Sans TC"', 'sans-serif'],
        mono: ['"Roboto Mono"', 'ui-monospace', 'monospace'],
      },
      // Every colour is a variable of the theme in force (light or dark),
      // set in tailwind.input.css: the names say what a colour is for, the
      // theme says which colour it is. Change a value there, not here.
      colors: Object.fromEntries(
        ['n0', 'n1', 'n2', 'n3', 'n4', 'n5', 'n6', 't1', 't2', 't3', 't4', 'ab', 'ac', 'ag', 'aa', 'ar', 'av', 'ao']
          .map((name) => [name, `rgb(var(--gw-${name}) / <alpha-value>)`]),
      ),
    },
  },
};
