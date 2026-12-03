(() => {
  const nav = document.getElementById('site-nav');
  const toggle = nav.querySelector('.nav__hamburger');

  function setOpen(open) {
    nav.classList.toggle('nav--open', open);
    toggle.setAttribute('aria-expanded', String(open));
  }

  toggle.addEventListener('click', () => setOpen(!nav.classList.contains('nav--open')));
  nav.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !nav.classList.contains('nav--open')) return;
    setOpen(false);
    toggle.focus();
  });
  nav.addEventListener('focusout', event => {
    if (event.relatedTarget && !nav.contains(event.relatedTarget)) setOpen(false);
  });
  matchMedia('(max-width: 1100px)').addEventListener('change', () => setOpen(false));
})();
