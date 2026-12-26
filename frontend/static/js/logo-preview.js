/* Apercu local du logo choisi (formulaires de creation / modification). */
(function () {
    'use strict';

    var input = document.querySelector('input[name="logo"]');
    var preview = document.querySelector('[data-logo-preview]');
    if (!input || !preview) { return; }

    input.addEventListener('change', function () {
        var file = input.files && input.files[0];
        if (!file || !window.FileReader) { return; }
        var reader = new FileReader();
        reader.onload = function (event) {
            preview.src = event.target.result;
        };
        reader.readAsDataURL(file);
    });
})();
