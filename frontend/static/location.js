/* Bouton « Utiliser ma position actuelle » : remplit latitude / longitude.
   Elements attendus : #geo-btn, #loc-lat, #loc-lng, #geo-msg (facultatif).
   La geolocalisation du navigateur exige HTTPS ou localhost. */
(function () {
    var btn = document.getElementById('geo-btn');
    if (!btn) return;
    var lat = document.getElementById('loc-lat');
    var lng = document.getElementById('loc-lng');
    var msg = document.getElementById('geo-msg');

    function show(text) {
        if (msg) { msg.hidden = false; msg.textContent = text; }
    }

    if (!('geolocation' in navigator)) {
        btn.disabled = true;
        show("La localisation n'est pas disponible sur ce navigateur : saisissez les coordonnées à la main.");
        return;
    }
    if (!window.isSecureContext) {
        btn.disabled = true;
        show("La localisation du navigateur exige HTTPS (ou localhost). Vous pouvez saisir les coordonnées à la main.");
        return;
    }
    btn.addEventListener('click', function () {
        show('Recherche de votre position…');
        navigator.geolocation.getCurrentPosition(function (pos) {
            lat.value = pos.coords.latitude.toFixed(6);
            lng.value = pos.coords.longitude.toFixed(6);
            show('Position trouvée (précision ±' + Math.round(pos.coords.accuracy) +
                 ' m). Vérifiez puis enregistrez.');
        }, function (err) {
            show(err.code === 1
                ? "Localisation refusée. Autorisez-la dans le navigateur (icône cadenas), puis réessayez."
                : 'Position indisponible pour le moment. Réessayez ou saisissez les coordonnées à la main.');
        }, { enableHighAccuracy: true, timeout: 20000 });
    });
})();
