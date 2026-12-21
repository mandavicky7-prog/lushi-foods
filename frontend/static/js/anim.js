/* Animations sobres de Lushi Foods (accueil + espace proprietaire).
   - apparitions au scroll (IntersectionObserver)
   - compteurs qui s'incrementent
   - parallaxe legere du hero
   - barre de progression du scroll
   - pop de la pastille panier quand son compteur change
   Respecte prefers-reduced-motion. Aucune dependance, aucun build. */
(function () {
    'use strict';

    var reduceMotion = window.matchMedia
        && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    /* --- Barre de progression du scroll --------------------------------- */
    if (!reduceMotion) {
        var bar = document.createElement('div');
        bar.className = 'scroll-progress';
        bar.setAttribute('aria-hidden', 'true');
        var fill = document.createElement('span');
        bar.appendChild(fill);
        document.body.appendChild(bar);

        var progressTick = false;
        var updateProgress = function () {
            var max = document.documentElement.scrollHeight - window.innerHeight;
            var ratio = max > 0 ? Math.min(1, Math.max(0, window.scrollY / max)) : 0;
            fill.style.transform = 'scaleX(' + ratio + ')';
            progressTick = false;
        };
        window.addEventListener('scroll', function () {
            if (!progressTick) {
                progressTick = true;
                window.requestAnimationFrame(updateProgress);
            }
        }, { passive: true });
        updateProgress();
    }

    /* --- Apparitions au scroll ----------------------------------------- */
    var revealItems = Array.prototype.slice.call(document.querySelectorAll('.reveal'));
    if ('IntersectionObserver' in window && !reduceMotion) {
        var revealObserver = new IntersectionObserver(function (entries) {
            entries.forEach(function (entry) {
                if (entry.isIntersecting) {
                    entry.target.classList.add('is-visible');
                    revealObserver.unobserve(entry.target);
                }
            });
        }, { rootMargin: '0px 0px -8% 0px', threshold: 0.08 });
        revealItems.forEach(function (el) { revealObserver.observe(el); });
    } else {
        revealItems.forEach(function (el) { el.classList.add('is-visible'); });
    }

    /* --- Compteurs (count-up) ------------------------------------------- */
    var animateCount = function (el) {
        var target = parseInt(el.getAttribute('data-count'), 10) || 0;
        if (reduceMotion || target === 0) {
            el.textContent = String(target);
            return;
        }
        var start = null;
        var duration = 800;
        var step = function (ts) {
            if (start === null) { start = ts; }
            var progress = Math.min(1, (ts - start) / duration);
            var eased = 1 - Math.pow(1 - progress, 3);
            el.textContent = String(Math.round(target * eased));
            if (progress < 1) { window.requestAnimationFrame(step); }
        };
        window.requestAnimationFrame(step);
    };

    var counters = Array.prototype.slice.call(document.querySelectorAll('[data-count]'));
    if ('IntersectionObserver' in window && !reduceMotion) {
        var countObserver = new IntersectionObserver(function (entries) {
            entries.forEach(function (entry) {
                if (entry.isIntersecting) {
                    animateCount(entry.target);
                    countObserver.unobserve(entry.target);
                }
            });
        }, { threshold: 0.4 });
        counters.forEach(function (el) { countObserver.observe(el); });
    }

    /* --- Parallaxe legere du visuel du hero ----------------------------- */
    var heroVisual = document.querySelector('.prem-hero-visual');
    if (heroVisual && !reduceMotion) {
        var heroTick = false;
        window.addEventListener('scroll', function () {
            if (heroTick) { return; }
            heroTick = true;
            window.requestAnimationFrame(function () {
                var offset = Math.min(60, window.scrollY * 0.08);
                if (offset > 0) {
                    heroVisual.style.transform = 'translateY(' + offset.toFixed(2) + 'px)';
                }
                heroTick = false;
            });
        }, { passive: true });
    }

    /* --- Pop de la pastille panier -------------------------------------- */
    var badge = document.querySelector('.appbar-actions .cart-badge');
    if (badge) {
        var current = badge.textContent.trim();
        var previous = null;
        try { previous = window.sessionStorage.getItem('lushi-cart-count'); } catch (e) {}
        if (previous !== null && previous !== current) {
            badge.classList.add('is-pop');
        }
        try { window.sessionStorage.setItem('lushi-cart-count', current); } catch (e) {}
    }
})();
