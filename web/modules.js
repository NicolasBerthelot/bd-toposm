/* BD France Édition — modules thématiques.
 *
 * Un module est un sous-ensemble de couches BD TOPO. L'activer ne montre que
 * les objets issus de ces couches : la carte s'allège, et l'on peut concevoir
 * pour chaque module ses propres outils sans les imposer aux autres.
 *
 * Mécanique : iD masque un objet quand TOUTES les règles de filtrage qu'il
 * satisfait sont désactivées (`context.features()`). On enregistre une règle
 * par module, qui reconnaît la couche d'origine au préfixe du
 * `ref:FR:IGN:cleabs` (les ways membres d'une relation héritent des règles de
 * leur relation). Les objets des sources tierces n'ont pas de cleabs : leur
 * couche se lit à leur identifiant propre (`IDENTIFIANTS`, le pendant de
 * `store.IDENTITY_TAGS` côté serveur). Activer un module = désactiver toutes les règles d'iD,
 * n'activer que celle du module. Les objets créés par l'utilisateur, sans
 * version ni cleabs, ne sont jamais masqués par iD : ils restent visibles.
 *
 * Le serveur filtre aussi : le module pose un cookie `bdf_layers` que l'API
 * lit sur `/api/0.6/map.json` (cf. api.py) et ne renvoie que les couches du
 * module. Les tuiles sont donc légères, ce qui permet à certains modules de
 * charger la donnée à un zoom plus faible (`minZoom`, `tileZoom`) — une
 * commune entière à l'écran pour les limites administratives.
 *
 * Chaque module règle aussi la carte pour son thème (`carte` dans
 * guichets.json) : fond, surcouches, remplissage des surfaces, fond atténué.
 * On ne corrige pas une route comme on place une borne de recharge : la
 * route se cale sur la photo, la borne sur le plan des rues. Ces réglages ne
 * sont que des points de départ : un fond choisi par l'utilisateur dans un
 * module est retenu pour ce module, et la vue générale retrouve ceux qu'il
 * avait avant d'entrer dans un module (cf. « Réglages de carte » plus bas).
 *
 * L'état est porté par le paramètre `module=` de l'URL (partageable) et
 * mémorisé dans le navigateur.
 */
(function (global) {
  'use strict';

  // L'URL telle qu'ouverte, avant qu'iD n'y écrive son fond (`background=`).
  var HASH_INITIAL = window.location.hash;

  // La vue générale, puis un module par guichet de `guichets.json` (passé à
  // `init`) : l'accueil et cette barre lisent le même catalogue. Sans
  // catalogue, seule la vue générale reste proposée.
  var GENERAL = { id: 'general', label: 'Vue générale', tout: true,
                  description: 'Toutes les couches converties.' };
  var MODULES = [GENERAL];

  function chargerGuichets(guichets) {
    (guichets || []).forEach(function (g) {
      if (!g.couches || !g.couches.length) return;
      MODULES.push({ id: g.id, label: g.label, couches: g.couches, description: g.description,
                     minZoom: g.minZoom, tileZoom: g.tileZoom, carte: g.carte });
    });
  }

  var STOCKAGE = 'bdf-module';
  var CLE_REGLE = 'module_';
  var COOKIE = 'bdf_layers';               // lu par l'API, cf. api.py
  var ZOOM_EDITION = 16;                   // valeurs par défaut d'iD
  var ZOOM_TUILES = 16;

  // Tag d'identifiant → couche, pour les sources hors BD Topo.
  var IDENTIFIANTS = { 'ref:EU:EVSE': 'irve', 'annuaire:id': 'annuaire_service_public' };

  var context, prefixes, actif = null, liste, badge;

  function couche(tags) {
    var cleabs = tags['ref:FR:IGN:cleabs'];
    if (cleabs) return prefixes[cleabs.slice(0, 8)];
    for (var cle in IDENTIFIANTS) if (tags[cle]) return IDENTIFIANTS[cle];
    return undefined;
  }

  // Une règle de filtrage iD par module, ajoutée à la suite des règles natives.
  // `features.features()` et `features.keys()` renvoient les structures
  // internes : les enrichir suffit, iD les parcourt à chaque calcul.
  function enregistrerRegles() {
    var features = context.features();
    var rules = features.features();
    var keys = features.keys();
    MODULES.forEach(function (m) {
      if (m.tout) return;
      var couches = {};
      m.couches.forEach(function (c) { couches[c] = true; });
      var key = CLE_REGLE + m.id;
      if (rules[key]) return;
      keys.push(key);
      rules[key] = {
        filter: function (tags) { return !!couches[couche(tags)]; },
        enabled: true,
        count: 0,
        currentMax: Infinity,
        defaultMax: Infinity,
        enable: function () { this.enabled = true; this.currentMax = this.defaultMax; },
        disable: function () { this.enabled = false; this.currentMax = 0; },
        hidden: function () { return this.count === 0 && !this.enabled || this.count > this.currentMax; },
        autoHidden: function () { return this.hidden() && this.currentMax > 0; }
      };
    });
  }

  function parId(id) {
    for (var i = 0; i < MODULES.length; i++) if (MODULES[i].id === id) return MODULES[i];
    return null;
  }

  function lireHash() {
    var q = iD.utilStringQs(window.location.hash);
    return q.module || null;
  }

  function ecrireHash(id) {
    var valeur = id === 'general' ? null : id;
    if (iD.patchHash) { iD.patchHash({ module: valeur }); return; }
    var q = iD.utilStringQs(window.location.hash);
    if (valeur) q.module = valeur; else delete q.module;
    window.history.replaceState(null, '', '#' + iD.utilQsString(q, true));
  }

  function memoriser(id) {
    try { window.localStorage.setItem(STOCKAGE, id); } catch (e) { /* navigation privée */ }
  }
  function memorise() {
    try { return window.localStorage.getItem(STOCKAGE); } catch (e) { return null; }
  }

  // Couches demandées au serveur. Le cookie est posé avant tout rechargement
  // de tuiles ; en vue générale il est effacé et l'API renvoie tout.
  function poserCookie(m) {
    var valeur = m.tout ? '' : m.couches.join(',');
    document.cookie = COOKIE + '=' + encodeURIComponent(valeur) + '; path=/; SameSite=Lax'
      + (valeur ? '' : '; max-age=0');
  }


  // ------------------------------------------------------ réglages de carte
  //
  // Un état de carte : { fond, surcouches, remplissage }, lu et posé par les
  // API d'iD (`context.background()`, `context.map().activeAreaFill`). Les
  // états de l'utilisateur sont gardés par module dans le navigateur : ceux
  // de la vue générale (ses propres réglages), et ceux d'un module quand il
  // s'est écarté des réglages du thème.

  var STOCKAGE_CARTE = 'bdf-carte';

  function lireCartes() {
    try { return JSON.parse(window.localStorage.getItem(STOCKAGE_CARTE)) || {}; } catch (e) { return {}; }
  }
  function ecrireCartes(cartes) {
    try { window.localStorage.setItem(STOCKAGE_CARTE, JSON.stringify(cartes)); } catch (e) { /* idem */ }
  }

  // Le repère de position (« locator ») d'iD n'est pas un choix de thème : on
  // n'y touche jamais.
  function estRepere(id) { return /locator/.test(id || ''); }

  function etatCarte() {
    var fond = context.background().baseLayerSource();
    return {
      fond: fond ? fond.id : null,
      surcouches: context.background().overlayLayerSources()
        .map(function (s) { return s.id; })
        .filter(function (id) { return id && !estRepere(id); })
        .sort(),
      remplissage: context.map().activeAreaFill()
    };
  }

  // Réglages du thème, ramenés à un état : premier fond présent au catalogue.
  function etatDuTheme(m) {
    var c = m.carte || {};
    var fonds = [].concat(c.fond || []);
    var fond = null;
    for (var i = 0; i < fonds.length && !fond; i++) {
      if (context.background().findSource(fonds[i])) fond = fonds[i];
    }
    return {
      fond: fond,
      surcouches: (c.surcouches || []).filter(function (id) {
        return !!context.background().findSource(id);
      }).sort(),
      remplissage: c.remplissage || null
    };
  }

  function memesEtats(a, b) {
    return a.fond === b.fond && a.remplissage === b.remplissage
      && a.surcouches.join(',') === b.surcouches.join(',');
  }

  // Pose un état. Une valeur absente (null) laisse le réglage courant.
  function poserCarte(etat) {
    var bg = context.background();
    if (etat.fond) {
      var source = bg.findSource(etat.fond);
      var courant = bg.baseLayerSource();
      if (source && (!courant || courant.id !== source.id)) bg.baseLayerSource(source);
    }
    if (etat.surcouches) {
      var voulues = {};
      etat.surcouches.forEach(function (id) { voulues[id] = true; });
      bg.overlayLayerSources().slice().forEach(function (s) {
        if (!estRepere(s.id) && !voulues[s.id]) bg.toggleOverlayLayer(s);
        delete voulues[s.id];
      });
      Object.keys(voulues).forEach(function (id) {
        var s = bg.findSource(id);
        if (s) bg.toggleOverlayLayer(s);
      });
    }
    if (etat.remplissage && context.map().activeAreaFill() !== etat.remplissage) {
      context.map().activeAreaFill(etat.remplissage);
    }
  }

  // En quittant `depuis` : retenir ce que l'utilisateur y a réglé. Pour la
  // vue générale, tout ; pour un module, seulement s'il s'écarte du thème.
  function retenirCarte(depuis) {
    var cartes = lireCartes();
    var etat = etatCarte();
    if (depuis.tout) cartes.general = etat;
    else if (memesEtats(etat, etatDuTheme(depuis))) delete cartes[depuis.id];
    else cartes[depuis.id] = etat;
    ecrireCartes(cartes);
  }

  function reglerCarte(depuis, vers, options) {
    var cartes = lireCartes();
    if (depuis) retenirCarte(depuis);
    else if (!vers.tout && !cartes.general) {
      // Arrivée directe dans un module : les réglages d'iD à cet instant
      // sont ceux de l'utilisateur, à retrouver en vue générale.
      cartes.general = etatCarte();
      ecrireCartes(cartes);
    }
    cartes = lireCartes();
    var auChargement = !depuis;
    var lien = auChargement && options && options.lienAvecFond;
    if (vers.tout) {
      // Au chargement en vue générale sans module quitté, iD a déjà rétabli
      // ses propres réglages ; si l'on avait quitté la page dans un module,
      // on retrouve ceux d'avant.
      if (!(auChargement && options && (lien || options.conserver)) && cartes.general) poserCarte(cartes.general);
    } else {
      var etat = cartes[vers.id] || etatDuTheme(vers);
      // Le fond et les surcouches d'un lien restent ceux du lien.
      if (lien) etat = { fond: null, surcouches: null, remplissage: etat.remplissage };
      poserCarte(etat);
    }
    document.body.classList.toggle('bdf-fond-attenue', !vers.tout && !!(vers.carte && vers.carte.fond_attenue));
  }

  function noteCarte(m) {
    if (m.tout || !m.carte) return '';
    var fond = etatDuTheme(m).fond;
    var source = fond && context.background().findSource(fond);
    var nom = source ? (typeof source.name === 'function' ? source.name() : source.id) : null;
    return 'Réglage du module « ' + m.label + ' »' + (nom ? ' : ' + nom + (m.carte.fond_attenue ? ' atténué' : '') : '')
      + '. ' + (m.carte.pourquoi || '') + ' Un autre fond choisi ici sera retenu pour ce module.';
  }

  function activer(id, options) {
    var m = parId(id) || MODULES[0];
    var features = context.features();
    var changement = !actif || actif.id !== m.id;
    if (m.tout) {
      // On ne touche aux cases d'iD que si l'on SORT d'un module : en vue
      // générale, les choix de l'utilisateur dans « Données de carte » restent
      // les siens.
      if (!options || !options.conserver) features.enableAll();
    } else {
      features.disableAll();
      features.enable(CLE_REGLE + m.id);
    }
    poserCookie(m);
    // `minEditableZoom` aligne aussi le zoom des tuiles sur sa valeur : on
    // repose le nôtre après.
    context.minEditableZoom(m.minZoom || ZOOM_EDITION);
    var connexion = context.connection();
    if (connexion && connexion.tileZoom) connexion.tileZoom(m.tileZoom || ZOOM_TUILES);
    if (changement) reglerCarte(actif, m, options);
    if (changement && connexion) {
      // Oublier les tuiles déjà chargées (pas les modifications en cours :
      // l'historique d'édition n'est pas touché) et recharger la vue avec le
      // nouveau filtre. Les objets déjà en mémoire restent masqués côté client.
      connexion.reset();
      context.loadTiles(context.projection);
    }
    actif = m;
    ecrireHash(m.id);
    memoriser(m.id);
    rafraichir();
  }

  function rafraichir() {
    if (liste) {
      liste.querySelectorAll('a').forEach(function (a) {
        var courant = a.dataset.module === actif.id;
        if (courant) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
      });
    }
    document.body.classList.toggle('bdf-module-actif', !actif.tout);
    document.body.style.setProperty('--bdf-module-note',
      JSON.stringify(actif.tout ? '' : 'Filtrage piloté par le module « ' + actif.label + ' ». Revenez à la vue générale pour choisir couche par couche.'));
    document.body.style.setProperty('--bdf-carte-note', JSON.stringify(noteCarte(actif)));
    compter();
  }

  // Nombre d'objets du module dans la vue courante, d'après les statistiques
  // qu'iD calcule à chaque redessin (`features.gatherStats`).
  function compter() {
    if (!badge || !actif) return;
    if (actif.tout) { badge.textContent = ''; badge.hidden = true; return; }
    var n = context.features().stats()[CLE_REGLE + actif.id] || 0;
    badge.hidden = false;
    badge.textContent = n ? n.toLocaleString('fr-FR') + (n > 1 ? ' objets à l’écran' : ' objet à l’écran') : 'aucun objet à l’écran';
  }

  // ------------------------------------------------------------------ DOM

  function construire(conteneur) {
    liste = conteneur.querySelector('.fr-nav__list');
    MODULES.forEach(function (m) {
      var li = document.createElement('li');
      li.className = 'fr-nav__item';
      var a = document.createElement('a');
      a.className = 'fr-nav__link';
      a.href = '#';
      a.dataset.module = m.id;
      a.title = m.description;
      a.textContent = m.label;
      a.addEventListener('click', function (e) {
        e.preventDefault();
        activer(m.id);
      });
      li.appendChild(a);
      liste.appendChild(li);
    });

    badge = conteneur.querySelector('.bdf-module-compte');
  }

  // ------------------------------------------------------------ démarrage

  function init(ctx, docsPrefixes, conteneur, guichets) {
    context = ctx;
    prefixes = docsPrefixes || {};
    chargerGuichets(guichets);
    enregistrerRegles();
    construire(conteneur);
    context.map().on('drawn.bdf-modules', compter);
    // Un lien vers un autre module (même page, autre `#module=`) doit agir
    // comme un clic dans la barre.
    window.addEventListener('hashchange', function () {
      var id = lireHash() || 'general';
      if (!actif || id !== actif.id) activer(id);
    });

    var demande = lireHash() || 'general';
    var precedent = memorise();
    // Un lien qui porte son fond (`background=`, qu'iD écrit dans l'URL) le
    // garde : c'est ce que l'on a voulu partager, ou l'état laissé au
    // rechargement précédent.
    var lienAvecFond = !!iD.utilStringQs(HASH_INITIAL).background;
    // Sans module dans l'URL et sans module mémorisé, iD garde ses propres
    // réglages ; si l'on revient d'un module, on rétablit tout.
    // Le catalogue d'imagerie doit être chargé pour retrouver les fonds.
    var demarrer = function () {
      activer(demande, { conserver: demande === 'general' && (!precedent || precedent === 'general'),
                         lienAvecFond: lienAvecFond });
    };
    // iD pose son propre fond une fois sa traduction et son catalogue
    // d'imagerie chargés : on attend qu'il l'ait fait, pour retenir les
    // réglages de l'utilisateur et non un vide (5 s au plus).
    var bg = context.background();
    var parti = false;
    var partir = function () {
      if (parti) return;
      parti = true;
      bg.on('change.bdf-attente', null);
      setTimeout(demarrer, 0);
    };
    if (bg.baseLayerSource()) partir();
    else {
      bg.on('change.bdf-attente', function () { if (bg.baseLayerSource()) partir(); });
      setTimeout(partir, 5000);
    }
  }

  // `estSource` : l'objet vient-il d'une source convertie (BD Topo ou tierce) ?
  // La page s'en sert pour savoir si le bouton ⓘ peut expliquer ses tags.
  function estSource(tags) {
    if (tags['ref:FR:IGN:cleabs']) return true;
    for (var cle in IDENTIFIANTS) if (tags[cle]) return true;
    return false;
  }

  global.bdfModules = { init: init, activer: activer, MODULES: MODULES, estSource: estSource };
})(window);
