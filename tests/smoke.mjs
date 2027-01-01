// Rauchtest: lädt index.html per file:// in Chrome und prüft Grundfunktionen.
// Aufruf: npm test; mit npm test <Pfad> prüft er eine andere index.html (etwa eine absichtlich kaputte Kopie).
// Jeder Bereich läuft parallel in einem eigenen Prozess; npm test -- --only <Bereich> prüft nur einen.
import { chromium } from 'playwright-core';
import { spawn } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';

const { values: { only }, positionals } = parseArgs({ options: { only: { type: 'string' } }, allowPositionals: true });
const file = resolve(positionals[0] ?? resolve(import.meta.dirname, '../index.html'));
const DEFAULT_VIEWPORT = { width: 640, height: 360 }; // klein, weil Chrome in Software rendert
let page; // Seite des Bereichs, den dieser Prozess prüft

let passes = 0, fails = 0;
const check = (cond, msg) => {
  console.log((cond ? 'PASS ' : 'FAIL ') + msg);
  if (cond) passes++; else fails++;
};

const load = async () => {
  await page.goto(pathToFileURL(file).href);
  await page.waitForFunction(() => window.DAB, null, { timeout: 60000 });
  // Die Spielschleife steht still; die Zeit läuft nur über DAB.run. Sonst rendert sie dauernd in Software und bremst alles.
  await page.evaluate(() => { window.requestAnimationFrame = () => 0; });
};
const start = (play, gm = 'air') => page.evaluate(async ({ play, gm }) => {
  DAB.G.play = play;
  await DAB.start({ scen: 'paris', gm, weapon: 'hk416', mode: 'smash' });
}, { play, gm });
const state = () => page.evaluate(() => DAB.G.state);
const time = () => page.evaluate(() => DAB.G.time);
const run = seconds => page.evaluate(s => DAB.run(s), seconds);
const errEl = () => page.textContent('#err');
const press = code => page.keyboard.press(code);
const setState = async s => { await page.evaluate(s => { DAB.G.state = s; }, s); await run(0.1); };

// Hilfe-Overlay (Issue #5): Sichtbarkeit und Tastenliste über das DOM
const helpVisible = () => page.evaluate(() => {
  const el = document.getElementById('help');
  return !!el && !el.classList.contains('hidden');
});
const overlayBox = () => page.evaluate(() => {
  const el = document.getElementById('help');
  const r = el.getBoundingClientRect();
  const overflowY = getComputedStyle(el).overflowY;
  return { top: r.top, bottom: r.bottom, fits: el.scrollHeight <= el.clientHeight, scrollable: overflowY === 'auto' || overflowY === 'scroll' };
});
const keyTexts =selector => page.evaluate(sel => [...document.querySelectorAll(sel + ' > div')]
  .map(d => d.textContent.replace(' (im Einsatz)', '')), selector);

// Jeder Bereich spielt einen eigenen Einsatz in frisch geladener Seite, weil DAB.start nicht von Boden- auf Drohnenmodus umschaltet
const missions = new Map();
const mission = (name, play, { menu, steps, gm }) => missions.set(name, async () => {
  await load();
  await menu?.();
  await start(play, gm);
  const t0 = await time();
  await run(0.2);
  check(await state() === 'play', `${name}: Einsatz läuft nach dem Start`);
  check(await time() > t0, `${name}: Spielzeit schreitet voran`);
  await steps();
  check((await errEl()).trim() === '', `${name}: #err ist leer`);
});

mission('feuern', 'ground', {
  steps: async () => {
    // Die Ersetzung im Bloom-Shader fällt still aus, wenn Three.js die gesuchte Zeile ändert
    check(await page.evaluate(() => DAB.bloomPass.materialHighPassFilter.fragmentShader.includes('vec4( 10.0 )')), 'Bloom: Ersetzung im Hochpass-Shader greift');

    // Abfangdrohne vom Waffentisch: Leertaste gehalten, Drohne per X zurückrufen, kein Dauerfeuer am Boden
    await page.evaluate(() => DAB.startUav());
    await run(0.5);
    check(await page.evaluate(() => DAB.G.uav === true), 'Abfangdrohne: startet vom Waffentisch');
    await page.keyboard.down('Space');
    await run(0.5);
    await press('KeyX');
    await run(0.1);
    const shotsAfterRecall = await page.evaluate(() => DAB.G.shots);
    await run(0.4);
    check(await page.evaluate(() => DAB.G.play) === 'ground', 'Abfangdrohne: X ruft die Drohne zurück');
    check(await page.evaluate(s => DAB.G.shots === s, shotsAfterRecall), 'Leertaste: gehaltene Leertaste schießt nach dem Rückruf nicht am Boden');
    await page.keyboard.up('Space');
    await run(0.1);
    const shotsBeforeRepress = await page.evaluate(() => DAB.G.shots);
    await page.keyboard.down('Space');
    await run(0.4);
    await page.keyboard.up('Space');
    check(await page.evaluate(s => DAB.G.shots > s, shotsBeforeRepress), 'Leertaste: nach erneutem Drücken feuert sie wieder am Boden');

    // Leertaste als zweite Feuertaste (Issue #3)
    const shots0 = await page.evaluate(() => DAB.G.shots);
    await page.keyboard.down('Space');
    await run(0.4);
    await page.keyboard.up('Space');
    check(await page.evaluate(s => DAB.G.shots > s, shots0), 'Leertaste: feuert am Boden');
    const shots1 = await page.evaluate(() => DAB.G.shots);
    await run(0.3);
    check(await page.evaluate(s => DAB.G.shots === s, shots1), 'Leertaste: nach dem Loslassen kein Feuer mehr');
    check((await keyTexts('#menuKeys')).some(k => /LEERTASTE/.test(k)), 'Leertaste: Startmenü nennt die Taste');
  },
});

mission('treppenhaus', 'ground', {
  steps: async () => {
    // Wechsel Dach ↔ Lafette läuft durchs Treppenhaus
    await press('Digit3');
    await run(0.6);
    check(await page.evaluate(() => DAB.G.lift?.stairs && DAB.P.onMount), 'Treppenhaus: Taste 3 auf dem Dach führt die Treppe hinunter');
    const frozen = () => page.evaluate(() => { const d = DAB.drones.at(-1); return { t: DAB.G.time, x: d.pos.x, y: d.pos.y, z: d.pos.z }; });
    await page.evaluate(() => DAB.spawnDrone('quad'));
    const w0 = await frozen();
    await run(0.5);
    check(JSON.stringify(await frozen()) === JSON.stringify(w0), 'Treppenhaus: Spielzeit und Gegner stehen während der Fahrt still');
    await run(1.9);
    check(await page.evaluate(() => DAB.G.lift?.stairs), 'Treppenhaus: Fahrt dauert nach 3 s noch an');
    await run(0.6);
    check(await page.evaluate(() => !DAB.G.lift && DAB.P.onMount && DAB.G.street), 'Treppenhaus: unten an der Lafette angekommen');
    await run(0.6);
    await press('KeyX');
    await run(3.5);
    check(await page.evaluate(() => !DAB.G.lift && !DAB.P.onMount && DAB.P.pos.y === DAB.world.roofH), 'Treppenhaus: X führt zurück aufs Dach');
    const shotsArrive = await page.evaluate(() => DAB.G.shots);
    await page.keyboard.down('Space');
    await run(0.4);
    check(await page.evaluate(s => DAB.G.shots === s, shotsArrive), 'Treppenhaus: nach der Ankunft 0,5 s kein Feuer');
    await page.keyboard.up('Space');
    await run(0.2);
    await page.evaluate(() => DAB.requestWeapon('mg6'));
    await run(0.5);
    const shotsSkip = await page.evaluate(() => DAB.G.shots);
    await page.keyboard.down('Space');
    await run(0.1);
    check(await page.evaluate(() => !DAB.G.lift && DAB.P.onMount), 'Treppenhaus: Leertaste überspringt die Fahrt');
    await run(1.0);
    check(await page.evaluate(s => DAB.G.shots === s, shotsSkip), 'Treppenhaus: gehaltene Leertaste feuert nach dem Überspringen nicht');
    await page.keyboard.up('Space');
    await press('KeyX');
    await run(0.5);
    await page.mouse.click(320, 180);
    await run(0.1);
    check(await page.evaluate(() => !DAB.G.lift && !DAB.P.onMount), 'Treppenhaus: Klick überspringt die Fahrt');
    // Taste T: Schwarzblende statt Fahrt, gespeichert über das Neuladen (am Ende dieses Einsatzes geprüft)
    await run(0.6);
    await press('KeyT');
    const stairsOff = async label => {
      await page.evaluate(() => DAB.requestWeapon('mg6'));
      await run(0.3);
      const t0 = await time();
      await run(0.4);
      check(await page.evaluate(t => !DAB.G.lift && DAB.P.onMount && DAB.G.time - t < 0.2, t0), label);
    };
    await stairsOff('Treppenhaus: mit T ausgeschaltet nur kurze Schwarzblende, Welt steht dabei still');
    check((await keyTexts('#menuKeys')).some(k => /^T.*Treppenhaus/.test(k)), 'Treppenhaus: Startmenü nennt Taste T');

    await load();
    await start('ground');
    await stairsOff('Treppenhaus: Einstellung von T bleibt nach dem Neuladen erhalten');
  },
});

mission('hilfe', 'ground', {
  menu: async () => {
    await press('KeyH');
    check(!await helpVisible(), 'Hilfe: H im Startmenü zeigt kein Overlay');
  },
  steps: async () => {
    check(!await helpVisible(), 'Hilfe: Overlay ist beim Einsatzstart ausgeblendet');
    await press('KeyH');
    check(await helpVisible(), 'Hilfe: H blendet das Overlay ein');
    const t = await time();
    await run(0.2);
    check(await state() === 'play' && await time() > t, 'Hilfe: Spiel läuft beim Einblenden weiter');
    const menuKeys = await keyTexts('#menuKeys');
    const helpKeys = await keyTexts('#helpKeys');
    check(menuKeys.length > 5 && JSON.stringify(menuKeys) === JSON.stringify(helpKeys), 'Hilfe: Startmenü und Overlay zeigen dieselbe Tastenliste');
    await press('KeyH');
    check(!await helpVisible(), 'Hilfe: erneutes H blendet das Overlay aus');

    await press('KeyP');
    check(await state() === 'pause', 'ground: P pausiert');
    const tPause = await time();
    await run(0.2);
    check(await time() === tPause, 'ground: Spielzeit steht in der Pause');

    await press('KeyH');
    check(await helpVisible(), 'Hilfe: H blendet das Overlay in der Pause ein');
    await press('KeyH');
    check(!await helpVisible() && await state() === 'pause', 'Hilfe: H schließt das Overlay in der Pause');
    await press('KeyH');
    await page.click('#btnResume');
    check(await state() === 'play' && await helpVisible(), 'Hilfe: Overlay bleibt nach dem Fortsetzen sichtbar');

    // Kleine Fenster: Overlay bleibt im Viewport, zugänglich und lässt die Pausenbuttons frei
    for (const [w, h] of [[600, 320], [600, 500]]) {
      await page.setViewportSize({ width: w, height: h });
      const play = await overlayBox();
      check(play.top >= 0 && play.bottom <= h, `Hilfe: Overlay passt bei ${w}×${h} in den Viewport`);
      check(play.fits, `Hilfe: alle Einträge bei ${w}×${h} im Einsatz sichtbar (dort lässt sich nicht scrollen)`);
      await press('KeyP');
      const paused = await overlayBox();
      const buttons = await page.evaluate(() => ['btnResume', 'btnMenu1']
        .map(id => document.getElementById(id).getBoundingClientRect())
        .map(r => ({ top: r.top, bottom: r.bottom })));
      check(buttons.every(b => b.top >= 0 && b.bottom <= h), `Hilfe: Pausenbuttons liegen bei ${w}×${h} im Viewport`);
      check(buttons.every(b => b.bottom <= paused.top || b.top >= paused.bottom), `Hilfe: Overlay verdeckt bei ${w}×${h} keine Pausenbuttons`);
      check(paused.top >= 0 && paused.bottom <= h && (paused.scrollable || paused.fits), `Hilfe: Overlay in der Pause bei ${w}×${h} im Viewport und erreichbar`);
      await page.click('#btnResume');
    }
    await page.setViewportSize(DEFAULT_VIEWPORT);

    await setState('over');
    check(!await helpVisible(), 'Hilfe: beim Game-Over erscheint kein Overlay');
    await press('KeyH');
    check(!await helpVisible(), 'Hilfe: H beim Game-Over zeigt kein Overlay');
    await setState('brief');
    await press('KeyH');
    check(!await helpVisible(), 'Hilfe: H im Briefing zeigt kein Overlay');
  },
});

// Kampfpanzer Leopard 2A7 (SPEC 14.4): Modell lädt auch über file://, Ketten laufen, Abschuss bis zum Wrack
mission('panzer', 'ground', {
  gm: 'land',
  steps: async () => {
    check(await page.evaluate(() => DAB.loadTankModel()), 'Panzermodell: lädt über file://');
    const tank = await page.evaluate(() => {
      const d = DAB.spawnEnemy('tank', 1); window._tank = d;
      return d && { glb: !!d.mesh.getObjectByName('Hull'), tracks: d.parts.tracks.length };
    });
    check(tank?.glb && tank.tracks === 2, 'Panzermodell: Leopard 2A7 mit zwei Ketten im Spiel');
    await run(2);
    check(await page.evaluate(() => window._tank.parts.tracks.length === 2 && window._tank.parts.tracks.every(tr => tr.s !== 0)), 'Panzermodell: Ketten laufen bei Fahrt');
    const hits = await page.evaluate(() => {
      const d = window._tank, { Vector3 } = DAB.THREE, up = new Vector3(0, 1, 0);
      const shot = z => { // Schuss quer zur Wanne, z Meter vor der Mitte und 1,2 m über dem Boden
        const at = x => new Vector3(x, 1.2, z).applyAxisAngle(up, d.hdg).add(d.foot), p0 = at(-20);
        return DAB.segHit(d, p0, at(20).sub(p0), d.T.r) >= 0;
      };
      return { bow: shot(3.8), stern: shot(-3.8), beyond: shot(5.5) };
    });
    check(hits.bow && hits.stern && !hits.beyond, 'Panzermodell: Schüsse treffen Bug und Heck, aber nicht davor');
    const pushed = await page.evaluate(() => {
      const d = window._tank, { Vector3 } = DAB.THREE, up = new Vector3(0, 1, 0), old = DAB.P.pos.clone();
      const res = [[1.8, 3.35], [-1.8, 3.35], [0, 3.85], [0, -3.85]].map(([x, z]) => {
        DAB.P.pos.copy(new Vector3(x, 0, z).applyAxisAngle(up, d.hdg).add(d.foot)); DAB.pushOutOfTanks(0.35);
        const l = DAB.P.pos.clone().sub(d.foot).applyAxisAngle(up, -d.hdg);
        return Math.abs(l.x) > 1.9 || Math.abs(l.z) > 4.05;
      });
      DAB.P.pos.copy(old);
      return res;
    });
    check(pushed.every(Boolean), 'Panzermodell: Spieler steht nicht in Ecken, Bug oder Heck');
    await page.evaluate(() => { for (let i = 0; i < 3; i++) DAB.damageEnemy(window._tank, 60); });
    check(await page.evaluate(() => window._tank.dmgStage === 2), 'Panzermodell: Schadensstufe 2 unter 40 % Leben');
    await page.evaluate(() => DAB.killDrone(window._tank, false));
    await run(0.5);
    const wreck = await page.evaluate(() => {
      const d = window._tank, mats = [];
      d.mesh.getObjectByName('Hull').traverse(o => { if (o.isMesh && o.material.map) mats.push(o.material); });
      return { dead: !d.alive, inScene: DAB.drones.includes(d) && d.mesh.parent === DAB.world.group,
        dark: mats.length > 0 && mats.every(m => m.color.r < 0.1), turret: d.parts.turret.rotation.z !== 0 };
    });
    check(wreck.dead && wreck.inScene, 'Panzermodell: Abschuss hinterlässt ein Wrack');
    check(wreck.dark && wreck.turret, 'Panzermodell: Wrack mit abgedunkelter Textur und verschobenem Turm');
  },
});

mission('drohne', 'drone', {
  steps: async () => {
    // In der Drohne bleibt die Leertaste das Steigen
    const y0 = await page.evaluate(() => DAB.DR.pos.y);
    await page.keyboard.down('Space');
    await run(0.6);
    await page.keyboard.up('Space');
    check(await page.evaluate(y => DAB.DR.pos.y > y + 0.5, y0), 'Leertaste: steigt in der Drohne');

    await press('KeyH');
    check(await helpVisible(), 'Hilfe: H blendet das Overlay im Pilotenmodus ein');
    const keys = await keyTexts('#helpKeys');
    check(keys.some(k => /Boost/i.test(k)) && keys.some(k => /FPV/i.test(k)), 'Hilfe: Overlay zeigt die Drohnen-Steuerung');
  },
});

const checkThree = () => {
  // Three.js: package.json dient nur Dependabot, geladen wird die Version aus der Import-Map
  const threeWanted = JSON.parse(readFileSync(resolve(import.meta.dirname, '../package.json'), 'utf8')).devDependencies.three;
  const threeUsed = [...readFileSync(file, 'utf8').matchAll(/\/npm\/three@([^/]+)\//g)].map(m => m[1]);
  check(threeUsed.length === 2 && threeUsed.every(v => v === threeWanted), `Three.js: Import-Map (${threeUsed.join(', ')}) passt zu package.json (${threeWanted})`);
};

// Einen Bereich in diesem Prozess prüfen
const runMission = async name => {
  const browser = await chromium.launch({
    channel: 'chrome',
    args: ['--use-gl=swiftshader', '--enable-unsafe-swiftshader'],
  });
  const errors = [];
  try {
    page = await browser.newPage({ viewport: DEFAULT_VIEWPORT });
    page.setDefaultTimeout(20000);
    page.on('pageerror', e => errors.push(String(e)));
    page.on('console', m => m.type() === 'error' && errors.push(m.text()));
    await missions.get(name)();
    check(errors.length === 0, `${name}: keine Konsolenfehler` + (errors.length ? ': ' + errors.join(' | ') : ''));
  } catch (e) {
    check(false, `${name}: Test abgebrochen: ` + e.message.split('\n')[0]);
    if (errors.length) console.log('Fehler der Seite: ' + errors.join(' | '));
  } finally {
    await browser.close();
  }
};

// Einen Bereich in einem eigenen Prozess prüfen; die Ausgabe erscheint am Stück, wenn er fertig ist
const spawnMission = name => new Promise(done => {
  const child = spawn(process.execPath, [fileURLToPath(import.meta.url), file, '--only', name], { stdio: ['ignore', 'pipe', 'pipe'] });
  let out = '';
  for (const stream of [child.stdout, child.stderr]) stream.setEncoding('utf8').on('data', d => { out += d; });
  child.on('close', code => {
    const lines = out.trimEnd().split('\n');
    const summary = lines.at(-1).match(/^(\d+) PASS, (\d+) FAIL$/);
    if (summary) lines.pop();
    if (lines.length) console.log(lines.join('\n'));
    passes += Number(summary?.[1] ?? 0);
    fails += Number(summary?.[2] ?? 0);
    if (!summary || (code !== 0 && summary[2] === '0')) check(false, `${name}: Prozess endete mit Exit-Code ${code}`);
    done();
  });
});

if (only !== undefined && !missions.has(only)) {
  console.error(`Unbekannter Bereich „${only}“, möglich sind: ${[...missions.keys()].join(', ')}`);
  process.exit(1);
}
if (only !== undefined) await runMission(only);
else {
  checkThree();
  await Promise.all([...missions.keys()].map(spawnMission));
}
console.log(`${passes} PASS, ${fails} FAIL`);
process.exit(fails ? 1 : 0);
