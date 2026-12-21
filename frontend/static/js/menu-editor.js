/* Editeur de plat : lignes dynamiques (tailles / ingredients) + apercu en direct.
   Sans JS, le formulaire reste un formulaire classique (lignes existantes). */
(function () {
    'use strict';

    var form = document.querySelector('[data-menu-editor]');
    if (!form) { return; }

    function optionsDevise(nomSelect) {
        var source = document.querySelector('select[name="' + nomSelect + '"]');
        if (source) {
            return Array.prototype.map.call(source.options, function (option) {
                return '<option value="' + option.value + '">' + option.textContent.trim() + '</option>';
            }).join('');
        }
        return '<option value="USD">USD</option><option value="CDF">CDF</option>';
    }

    function modele(type) {
        if (type === 'size') {
            return '<div class="option-row" data-option-row>' +
                '<input type="text" name="size_label" placeholder="Libellé (ex. Grande)" aria-label="Libellé de la taille">' +
                '<input type="text" name="size_detail" placeholder="Détail (ex. 26 cm)" aria-label="Détail de la taille">' +
                '<input type="number" name="size_price" min="0" step="0.01" placeholder="Supplément" aria-label="Supplément de prix">' +
                '<select name="size_price_currency" aria-label="Devise du supplément">' + optionsDevise('size_price_currency') + '</select>' +
                '<button class="btn ghost" type="button" data-remove-row>Supprimer</button>' +
                '</div>';
        }
        return '<div class="option-row option-row-extra" data-option-row>' +
            '<input type="hidden" name="extra_id" value="">' +
            '<input type="text" name="extra_name" placeholder="Ingrédient (ex. Fromage)" aria-label="Nom de l\'ingrédient">' +
            '<input type="number" name="extra_price" min="0" step="0.01" placeholder="Supplément" aria-label="Supplément de prix">' +
            '<select name="extra_price_currency" aria-label="Devise du supplément">' + optionsDevise('extra_price_currency') + '</select>' +
            '<input type="file" name="extra_image" accept="image/png,image/jpeg,image/webp,image/gif" aria-label="Image de l\'ingrédient">' +
            '<button class="btn ghost" type="button" data-remove-row>Supprimer</button>' +
            '</div>';
    }

    form.addEventListener('click', function (event) {
        var ajouter = event.target.closest('[data-add-row]');
        if (ajouter) {
            var type = ajouter.getAttribute('data-add-row');
            var liste = form.querySelector('[data-option-list="' + type + '"]');
            liste.insertAdjacentHTML('beforeend', modele(type));
            return;
        }
        var retirer = event.target.closest('[data-remove-row]');
        if (retirer) {
            retirer.closest('[data-option-row]').remove();
        }
    });

    /* Apercu en direct : nom, categorie, prix, tailles et ingredients. */
    function majApercu() {
        var nom = form.querySelector('[name="name"]');
        var categorie = form.querySelector('[name="category"]');
        var prix = form.querySelector('[name="price"]');
        document.getElementById('preview-name').textContent = nom.value || 'Nom du plat';
        document.getElementById('preview-category').textContent = categorie.value;
        document.getElementById('preview-price').textContent = prix.value || '0';

        var tailles = [];
        form.querySelectorAll('[name="size_label"]').forEach(function (input) {
            if (!input.value.trim()) { return; }
            var ligne = input.closest('[data-option-row]');
            var sup = ligne.querySelector('[name="size_price"]').value;
            var devise = ligne.querySelector('[name="size_price_currency"]').value;
            tailles.push('Taille : ' + input.value.trim() + (sup ? ' (+' + sup + ' ' + devise + ')' : ''));
        });
        document.getElementById('preview-sizes').innerHTML = tailles.map(function (texte) {
            return '<li>' + texte + '</li>';
        }).join('');

        var extras = [];
        form.querySelectorAll('[name="extra_name"]').forEach(function (input) {
            if (!input.value.trim()) { return; }
            var ligne = input.closest('[data-option-row]');
            var sup = ligne.querySelector('[name="extra_price"]').value;
            var devise = ligne.querySelector('[name="extra_price_currency"]').value;
            extras.push('+ ' + input.value.trim() + (sup ? ' (' + sup + ' ' + devise + ')' : ''));
        });
        document.getElementById('preview-extras').innerHTML = extras.map(function (texte) {
            return '<li>' + texte + '</li>';
        }).join('');
    }

    form.addEventListener('input', majApercu);
    form.addEventListener('change', majApercu);
})();
