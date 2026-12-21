/* =========================================================================
   fx.js - animations et interactions (Lushi Foods), sans dependance.
   Modules : reveal, counters, tilt, floatLayer, carousel3d, sheet, flyToCart,
   marquee (CSS), barre de progression, pop du panier.
   Respecte prefers-reduced-motion ; sans JS tout reste visible.
   ========================================================================= */
(function () {
    'use strict';

    var reduce = window.matchMedia
        && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    /* --- Barre de progression du scroll --------------------------------- */
    if (!reduce) {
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
            if (!progressTick) { progressTick = true; window.requestAnimationFrame(updateProgress); }
        }, { passive: true });
        updateProgress();
    }

    /* --- Apparition au scroll ------------------------------------------- */
    var revealEls = Array.prototype.slice.call(document.querySelectorAll('.fx-reveal'));
    if ('IntersectionObserver' in window && !reduce) {
        var revealObserver = new IntersectionObserver(function (entries) {
            entries.forEach(function (entry) {
                if (entry.isIntersecting) {
                    entry.target.classList.add('is-in');
                    revealObserver.unobserve(entry.target);
                }
            });
        }, { rootMargin: '0px 0px -8% 0px', threshold: 0.08 });
        revealEls.forEach(function (el) { revealObserver.observe(el); });
    } else {
        revealEls.forEach(function (el) { el.classList.add('is-in'); });
    }

    /* --- Compteurs (count-up) ------------------------------------------- */
    function animateCount(el) {
        var target = parseInt(el.getAttribute('data-count'), 10) || 0;
        if (reduce || target === 0) { el.textContent = String(target); return; }
        var start = null;
        var step = function (ts) {
            if (start === null) { start = ts; }
            var p = Math.min(1, (ts - start) / 800);
            el.textContent = String(Math.round(target * (1 - Math.pow(1 - p, 3))));
            if (p < 1) { window.requestAnimationFrame(step); }
        };
        window.requestAnimationFrame(step);
    }
    var counters = Array.prototype.slice.call(document.querySelectorAll('[data-count]'));
    if ('IntersectionObserver' in window && !reduce) {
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

    /* --- Inclinaison 3D des cartes -------------------------------------- */
    function initTilt(el) {
        if (reduce) { return; }
        var max = 6;
        el.addEventListener('pointermove', function (event) {
            if (event.pointerType === 'touch') { return; }
            var rect = el.getBoundingClientRect();
            var px = (event.clientX - rect.left) / rect.width;
            var py = (event.clientY - rect.top) / rect.height;
            el.style.setProperty('--mx', (px * 100) + '%');
            el.style.setProperty('--my', (py * 100) + '%');
            el.classList.add('is-tilting');
            el.style.transform = 'perspective(800px) rotateX(' + ((0.5 - py) * max * 2).toFixed(2) +
                'deg) rotateY(' + ((px - 0.5) * max * 2).toFixed(2) + 'deg) translateY(-3px)';
        });
        var reset = function () {
            el.classList.remove('is-tilting');
            el.style.transform = '';
        };
        el.addEventListener('pointerleave', reset);
        el.addEventListener('pointercancel', reset);
        el.addEventListener('touchstart', function () {
            el.style.transform = 'perspective(800px) rotateX(2deg)';
        }, { passive: true });
        el.addEventListener('touchend', reset);
    }
    document.querySelectorAll('.fx-tilt').forEach(initTilt);

    /* --- Calques flottants + parallaxe ---------------------------------- */
    var floatEls = Array.prototype.slice.call(document.querySelectorAll('.fx-float'));
    if (floatEls.length && !reduce) {
        var pointerX = 0, pointerY = 0;
        document.addEventListener('pointermove', function (event) {
            pointerX = event.clientX / window.innerWidth - 0.5;
            pointerY = event.clientY / window.innerHeight - 0.5;
            floatEls.forEach(function (el, index) {
                var depth = parseFloat(el.getAttribute('data-depth')) || (0.5 + (index % 3) * 0.3);
                el.style.translate = (pointerX * depth * 26).toFixed(1) + 'px ' +
                    (pointerY * depth * 20).toFixed(1) + 'px';
            });
        }, { passive: true });
        window.addEventListener('scroll', function () {
            var offset = window.scrollY;
            floatEls.forEach(function (el, index) {
                var depth = parseFloat(el.getAttribute('data-depth')) || 0.6;
                el.style.translate = (pointerX * depth * 26).toFixed(1) + 'px ' +
                    ((pointerY * depth * 20) + offset * depth * 0.06).toFixed(1) + 'px';
            });
        }, { passive: true });
    }

    /* --- Carrousel 3D enroule ------------------------------------------- */
    function initCarousel(root) {
        var slides = Array.prototype.slice.call(root.querySelectorAll('.fx-slide'));
        if (!slides.length) { return; }
        var n = slides.length;
        var active = 0;
        var timer = null;
        var dotsBox = root.querySelector('[data-car-dots]');
        var live = root.querySelector('[data-car-live]');
        var stage = root.querySelector('.fx-stage');

        if (dotsBox) {
            dotsBox.innerHTML = '';
            slides.forEach(function (_, i) {
                var dot = document.createElement('button');
                dot.type = 'button';
                dot.className = 'fx-dot';
                dot.setAttribute('aria-label', 'Aller à la carte ' + (i + 1));
                dot.addEventListener('click', function () { goTo(i); stopAuto(); });
                dotsBox.appendChild(dot);
            });
        }
        var dots = dotsBox ? Array.prototype.slice.call(dotsBox.children) : [];

        function layout() {
            slides.forEach(function (slide, i) {
                var delta = i - active;
                if (delta > n / 2) { delta -= n; }
                if (delta < -n / 2) { delta += n; }
                var abs = Math.abs(delta);
                var clamped = Math.min(abs, 3);
                slide.style.transform =
                    'translateX(calc(-50% + ' + (delta * 62) + '%)) ' +
                    'translateZ(' + (-clamped * 130) + 'px) ' +
                    'rotateY(' + (-delta * 16) + 'deg) ' +
                    'scale(' + (1 - clamped * 0.1).toFixed(3) + ')';
                slide.style.opacity = String(abs > 3 ? 0 : Math.max(0.25, 1 - abs * 0.22));
                slide.style.filter = 'blur(' + Math.min(abs * 0.8, 2) + 'px)';
                slide.style.zIndex = String(10 - abs);
                slide.classList.toggle('is-center', delta === 0);
                slide.querySelectorAll('a, button, input, select').forEach(function (el) {
                    el.tabIndex = delta === 0 ? 0 : -1;
                });
            });
            dots.forEach(function (dot, i) { dot.classList.toggle('is-active', i === active); });
            if (live) { live.textContent = 'Carte ' + (active + 1) + ' sur ' + n; }
        }

        function goTo(index) {
            active = ((index % n) + n) % n;
            layout();
        }
        function next() { goTo(active + 1); }
        function prev() { goTo(active - 1); }
        function startAuto() {
            if (reduce || n < 2) { return; }
            stopAuto();
            timer = window.setInterval(next, 5000);
        }
        function stopAuto() {
            if (timer) { window.clearInterval(timer); timer = null; }
        }

        slides.forEach(function (slide, i) {
            slide.addEventListener('click', function (event) {
                if (i !== active) {
                    event.preventDefault();
                    goTo(i);
                    stopAuto();
                }
            });
        });
        root.addEventListener('pointerenter', stopAuto);
        root.addEventListener('pointerleave', function () { if (!reduce) { startAuto(); } });
        root.addEventListener('focusin', stopAuto);

        var startX = null;
        stage.addEventListener('pointerdown', function (event) { startX = event.clientX; });
        stage.addEventListener('pointerup', function (event) {
            if (startX === null) { return; }
            var dx = event.clientX - startX;
            startX = null;
            if (Math.abs(dx) > 40) { (dx < 0 ? next : prev)(); stopAuto(); }
        });
        var wheelLock = false;
        stage.addEventListener('wheel', function (event) {
            if (Math.abs(event.deltaX) <= Math.abs(event.deltaY) || wheelLock) { return; }
            wheelLock = true;
            (event.deltaX > 0 ? next : prev)();
            stopAuto();
            window.setTimeout(function () { wheelLock = false; }, 350);
        }, { passive: true });
        root.addEventListener('keydown', function (event) {
            if (event.key === 'ArrowRight') { event.preventDefault(); next(); stopAuto(); }
            if (event.key === 'ArrowLeft') { event.preventDefault(); prev(); stopAuto(); }
        });
        root.querySelectorAll('[data-car-prev]').forEach(function (b) {
            b.addEventListener('click', function () { prev(); stopAuto(); });
        });
        root.querySelectorAll('[data-car-next]').forEach(function (b) {
            b.addEventListener('click', function () { next(); stopAuto(); });
        });
        var viewBtn = root.querySelector('[data-car-view]');
        if (viewBtn) {
            viewBtn.addEventListener('click', function () {
                root.classList.toggle('is-grid');
                viewBtn.textContent = root.classList.contains('is-grid') ? 'Carrousel' : 'Grille';
                stopAuto();
            });
        }
        layout();
        startAuto();
    }
    document.querySelectorAll('[data-carousel]').forEach(initCarousel);

    /* --- Panneau de composition ---------------------------------------- */
    var sheetDataEl = document.getElementById('sheet-data');
    var sheet = document.getElementById('compose-sheet');
    if (sheetDataEl && sheet) {
        var sheetData = JSON.parse(sheetDataEl.textContent);
        var CURRENCY = sheetData.currency || 'USD';
        var RATE = sheetData.cdf_per_usd_cent || 22;
        var backdrop = document.querySelector('[data-sheet-backdrop]');
        var imageEl = document.getElementById('sheet-image');
        var titleEl = document.getElementById('sheet-title');
        var categoryEl = document.getElementById('sheet-category');
        var sizesBox = document.getElementById('sheet-sizes');
        var extrasBox = document.getElementById('sheet-extras');
        var qtyValue = document.getElementById('sheet-qty-value');
        var totalEl = document.getElementById('sheet-total');
        var fallback = document.getElementById('sheet-fallback');
        var floatLayer = document.getElementById('sheet-float-layer');
        var current = null;
        var selectedSize = null;
        var selectedExtras = [];
        var qty = 1;
        var returnFocus = null;

        function toUsd(minor, cur) { return cur === 'CDF' ? Math.round(minor / RATE) : minor; }
        function fromUsd(cents, cur) { return cur === 'CDF' ? cents * RATE : cents; }
        function convert(minor, cur) {
            cur = cur || 'USD';
            if (cur === CURRENCY) { return minor; }
            return fromUsd(toUsd(minor, cur), CURRENCY);
        }
        function fmt(minor) {
            var value = minor / (CURRENCY === 'USD' ? 100 : 1);
            var parts = value.toFixed(2).split('.');
            var grouped = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ' ');
            return grouped + '.' + parts[1] + ' ' + (CURRENCY === 'USD' ? '$' : 'FC');
        }
        function total() {
            if (!current) { return 0; }
            var value = convert(current.price_amount, current.price_currency);
            if (selectedSize) { value += convert(selectedSize.price_amount, selectedSize.price_currency); }
            selectedExtras.forEach(function (extra) {
                value += convert(extra.price_amount, extra.price_currency);
            });
            return value * qty;
        }
        function renderTotal() {
            totalEl.textContent = fmt(total());
            totalEl.classList.remove('is-bump');
            void totalEl.offsetWidth;
            totalEl.classList.add('is-bump');
        }

        function renderSizes(item) {
            sizesBox.innerHTML = '';
            if (!item.sizes.length) {
                sizesBox.innerHTML = '<p class="muted">Une seule taille disponible.</p>';
                selectedSize = null;
                return;
            }
            selectedSize = item.sizes.find(function (s) { return s.is_default; }) || item.sizes[0];
            item.sizes.forEach(function (size) {
                var button = document.createElement('button');
                button.type = 'button';
                button.className = 'size-tile' + (size.id === selectedSize.id ? ' is-active' : '');
                button.setAttribute('data-size-id', size.id);
                button.innerHTML =
                    '<span class="size-picto" aria-hidden="true">' + size.label.charAt(0).toUpperCase() + '</span>' +
                    '<span><strong>' + size.label + '</strong>' +
                    (size.detail ? '<small>' + size.detail + '</small>' : '') + '</span>' +
                    '<span class="size-price">' + (size.price_amount ? '+' + fmt(convert(size.price_amount, size.price_currency)) : '') + '</span>';
                button.addEventListener('click', function () {
                    selectedSize = size;
                    sizesBox.querySelectorAll('.size-tile').forEach(function (b) {
                        b.classList.toggle('is-active', b === button);
                    });
                    renderTotal();
                });
                sizesBox.appendChild(button);
            });
        }

        function extraIcon(extra) {
            if (extra.image) {
                return '<img src="' + extra.image + '" alt="">';
            }
            return '<img src="/static/img/food/salade.png" alt="">';
        }

        function renderExtras(item) {
            extrasBox.innerHTML = '';
            selectedExtras = [];
            if (!item.extras.length) {
                extrasBox.innerHTML = '<p class="muted">Aucun ingrédient supplémentaire.</p>';
                return;
            }
            item.extras.forEach(function (extra) {
                var button = document.createElement('button');
                button.type = 'button';
                button.className = 'extra-btn';
                button.innerHTML = extraIcon(extra) +
                    '<span>' + extra.name +
                    (extra.price_amount ? '<small>+' + fmt(convert(extra.price_amount, extra.price_currency)) + '</small>' : '') +
                    '</span>';
                button.addEventListener('click', function () {
                    var index = selectedExtras.indexOf(extra);
                    if (index >= 0) {
                        selectedExtras.splice(index, 1);
                        button.classList.remove('is-active');
                        removeIngredient(extra.id);
                    } else {
                        selectedExtras.push(extra);
                        button.classList.add('is-active');
                        addIngredient(extra, button);
                    }
                    renderTotal();
                });
                extrasBox.appendChild(button);
            });
        }

        function addIngredient(extra, source) {
            if (!floatLayer) { return; }
            var span = document.createElement('span');
            span.className = 'sheet-ingredient';
            span.setAttribute('data-extra-id', extra.id);
            span.innerHTML = extra.image
                ? '<img src="' + extra.image + '" alt="">'
                : '<img src="/static/img/food/salade.png" alt="">';
            floatLayer.appendChild(span);

            var couche = floatLayer.getBoundingClientRect();
            var plat = imageEl.getBoundingClientRect();
            var index = floatLayer.children.length - 1;
            // Point d'arrivee SUR le plat (disque centre sur l'image du plat).
            var angle = index * 2.4;
            var rayon = Math.min(plat.width, plat.height) * 0.22;
            var cibleX = plat.left + plat.width / 2 + Math.cos(angle) * rayon - couche.left;
            var cibleY = plat.top + plat.height / 2 + Math.sin(angle) * rayon - couche.top;
            span.style.left = cibleX + 'px';
            span.style.top = cibleY + 'px';

            // Trajet direct : quitte la touche, rejoint le plat, puis se fige.
            if (!source || reduce || typeof span.animate !== 'function') { return; }
            var rect = source.getBoundingClientRect();
            var dx = (rect.left + rect.width / 2) - (couche.left + cibleX);
            var dy = (rect.top + rect.height / 2) - (couche.top + cibleY);
            span.animate([
                { transform: 'translate(' + dx + 'px, ' + dy + 'px) scale(0.5)', opacity: 0.15 },
                { transform: 'translate(0, 0) scale(1)', opacity: 1 }
            ], { duration: 550, easing: 'cubic-bezier(.22,.61,.36,1)' });
        }
        function removeIngredient(extraId) {
            if (!floatLayer) { return; }
            var span = floatLayer.querySelector('[data-extra-id="' + extraId + '"]');
            if (span) { span.remove(); }
        }

        function openSheet(itemId, trigger) {
            current = sheetData.items[String(itemId)];
            if (!current) { return; }
            returnFocus = trigger;
            titleEl.textContent = current.name;
            categoryEl.textContent = current.category;
            imageEl.src = current.image || '/static/img/food/assiette-2.png';
            imageEl.alt = current.name;
            qty = 1;
            qtyValue.textContent = '1';
            floatLayer.innerHTML = '';
            renderSizes(current);
            renderExtras(current);
            sheet.querySelector('[data-sheet-step="sizes"]').hidden = !current.sizes.length;
            sheet.querySelector('[data-sheet-step="extras"]').hidden = !current.extras.length;
            renderTotal();
            if (fallback) {
                fallback.action = current.cart_url;
                fallback.querySelector('[name="item_id"]').value = current.id;
            }
            backdrop.hidden = false;
            sheet.hidden = false;
            window.requestAnimationFrame(function () {
                backdrop.classList.add('is-open');
                sheet.classList.add('is-open');
            });
            document.body.style.overflow = 'hidden';
            var first = sheet.querySelector('button, a, input, select');
            if (first) { first.focus({ preventScroll: true }); }
        }

        function closeSheet() {
            backdrop.classList.remove('is-open');
            sheet.classList.remove('is-open');
            document.body.style.overflow = '';
            window.setTimeout(function () {
                backdrop.hidden = true;
                sheet.hidden = true;
            }, 450);
            if (returnFocus) { returnFocus.focus({ preventScroll: true }); }
        }

        document.addEventListener('click', function (event) {
            var opener = event.target.closest('[data-sheet-open]');
            if (opener) {
                event.preventDefault();
                openSheet(opener.getAttribute('data-sheet-open'), opener);
            }
        });
        sheet.querySelectorAll('[data-sheet-close]').forEach(function (b) {
            b.addEventListener('click', closeSheet);
        });
        backdrop.addEventListener('click', closeSheet);
        document.addEventListener('keydown', function (event) {
            if (sheet.hidden) { return; }
            if (event.key === 'Escape') { event.preventDefault(); closeSheet(); }
            if (event.key === 'Tab') {
                var focusables = Array.prototype.slice.call(
                    sheet.querySelectorAll('button, a, input, select, [tabindex="0"]')
                ).filter(function (el) { return !el.disabled; });
                if (!focusables.length) { return; }
                var firstEl = focusables[0];
                var lastEl = focusables[focusables.length - 1];
                if (event.shiftKey && document.activeElement === firstEl) {
                    event.preventDefault(); lastEl.focus();
                } else if (!event.shiftKey && document.activeElement === lastEl) {
                    event.preventDefault(); firstEl.focus();
                }
            }
        });
        sheet.querySelectorAll('[data-qty]').forEach(function (button) {
            button.addEventListener('click', function () {
                qty = Math.max(1, Math.min(99, qty + parseInt(button.getAttribute('data-qty'), 10)));
                qtyValue.textContent = String(qty);
                renderTotal();
            });
        });

        /* Fermeture par glissement vers le bas. */
        var handle = sheet.querySelector('[data-sheet-handle]');
        var dragStart = null;
        handle.addEventListener('pointerdown', function (event) { dragStart = event.clientY; });
        handle.addEventListener('pointerup', function (event) {
            if (dragStart !== null && event.clientY - dragStart > 90) { closeSheet(); }
            dragStart = null;
        });

        function popBadge(count) {
            var badge = document.querySelector('.appbar-actions .cart-badge, .fx-cart-float .cart-badge');
            if (!badge && count > 0) {
                var host = document.querySelector('.fx-cart-float') || document.querySelector('.appbar-actions .icon-btn[aria-label="Panier"]');
                if (host) {
                    badge = document.createElement('span');
                    badge.className = 'cart-badge';
                    host.appendChild(badge);
                }
            }
            if (!badge) { return; }
            badge.textContent = String(count);
            badge.classList.remove('is-pop');
            void badge.offsetWidth;
            badge.classList.add('is-pop');
        }

        function toast(message) {
            var el = document.createElement('div');
            el.className = 'fx-toast';
            el.textContent = message;
            document.body.appendChild(el);
            window.requestAnimationFrame(function () { el.classList.add('is-visible'); });
            window.setTimeout(function () {
                el.classList.remove('is-visible');
                window.setTimeout(function () { el.remove(); }, 300);
            }, 1800);
        }

        function flyToCart(source) {
            if (reduce || !source) { return; }
            var target = document.querySelector('.fx-cart-float .cart-badge')
                || document.querySelector('.appbar-actions .cart-badge')
                || document.querySelector('.fx-cart-float')
                || document.querySelector('.appbar-actions .icon-btn[aria-label="Panier"]');
            if (!target) { return; }
            var from = source.getBoundingClientRect();
            var to = target.getBoundingClientRect();
            var fly = document.createElement('img');
            fly.className = 'fx-fly';
            fly.src = source.currentSrc || source.src;
            fly.alt = '';
            fly.style.left = from.left + 'px';
            fly.style.top = from.top + 'px';
            fly.style.width = from.width + 'px';
            fly.style.height = from.height + 'px';
            document.body.appendChild(fly);
            var dx = (to.left + to.width / 2) - (from.left + from.width / 2);
            var dy = (to.top + to.height / 2) - (from.top + from.height / 2);
            var anim = fly.animate([
                { transform: 'translate(0, 0) scale(1) rotate(0deg)', opacity: 1 },
                { transform: 'translate(' + (dx * 0.5) + 'px, ' + (dy * 0.5 - 90) + 'px) scale(0.55) rotate(12deg)', opacity: 1, offset: 0.55 },
                { transform: 'translate(' + dx + 'px, ' + dy + 'px) scale(0.1) rotate(24deg)', opacity: 0.35 }
            ], { duration: 650, easing: 'cubic-bezier(.3,.7,.4,1)' });
            anim.onfinish = function () { fly.remove(); };
        }

        document.getElementById('sheet-add').addEventListener('click', function () {
            if (!current) { return; }
            var form = new FormData();
            var csrf = fallback.querySelector('[name="csrf_token"]').value;
            form.append('csrf_token', csrf);
            form.append('item_id', current.id);
            if (selectedSize) { form.append('size_id', selectedSize.id); }
            selectedExtras.forEach(function (extra) { form.append('extra_ids', extra.id); });
            form.append('qty', qty);

            fetch(current.cart_url, {
                method: 'POST',
                headers: { 'X-Requested-With': 'fetch' },
                body: form,
                credentials: 'same-origin'
            }).then(function (response) {
                if (!response.ok) { throw new Error('HTTP ' + response.status); }
                return response.json();
            }).then(function (json) {
                popBadge(json.cart_count);
                flyToCart(imageEl);
                toast('Ajouté');
                closeSheet();
            }).catch(function () {
                /* Repli : le formulaire classique prend le relais. */
                fallback.querySelector('[name="item_id"]').value = current.id;
                fallback.querySelector('[name="qty"]').value = qty;
                var sizeField = fallback.querySelector('[name="size_id"]');
                if (sizeField) { sizeField.value = selectedSize ? selectedSize.id : ''; }
                var extrasBox = document.getElementById('sheet-extra-fields');
                extrasBox.innerHTML = '';
                selectedExtras.forEach(function (extra) {
                    var input = document.createElement('input');
                    input.type = 'hidden';
                    input.name = 'extra_ids';
                    input.value = extra.id;
                    extrasBox.appendChild(input);
                });
                fallback.submit();
            });
        });
    }

    /* --- Pop du panier entre deux pages -------------------------------- */
    var badge = document.querySelector('.appbar-actions .cart-badge, .fx-cart-float .cart-badge');
    if (badge) {
        var currentCount = badge.textContent.trim();
        var previous = null;
        try { previous = window.sessionStorage.getItem('lushi-cart-count'); } catch (e) { /* ignore */ }
        if (previous !== null && previous !== currentCount) { badge.classList.add('is-pop'); }
        try { window.sessionStorage.setItem('lushi-cart-count', currentCount); } catch (e) { /* ignore */ }
    }
})();
