import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import vm from 'node:vm';
import * as vue from 'vue';
import { compileScript, parse } from 'vue/compiler-sfc';

const path = new URL('../src/components/JobAudioButton.vue', import.meta.url);
const { descriptor } = parse(await readFile(path, 'utf8'));
const { content } = compileScript(descriptor, { id: 'job-audio', inlineTemplate: true });

async function mountButton(fetchAudio = async () => new Blob()) {
  const downloads = [], players = [], revoked = [], errors = [];
  class Audio {
    paused = true;
    ended = false;
    currentTime = 0;
    constructor(url) { this.src = url; players.push(this); }
    async play() { this.paused = this.ended = false; }
    pause() { this.paused = true; this.onpause?.(); }
    finish() { this.ended = true; this.pause(); this.onended?.(); }
    removeAttribute(key) { delete this[key]; }
    load() {}
  }
  const context = vm.createContext({ AbortController, Audio, URL: {
    createObjectURL: () => 'blob:clip-' + downloads.length, revokeObjectURL: (url) => revoked.push(url),
  } });
  const module = new vm.SourceTextModule(content, { context });
  await module.link((specifier) => {
    const api = specifier === 'vue' ? vue : { fetchJobAudio(id, signal) {
      downloads.push({ id, signal });
      return fetchAudio(id, signal);
    } };
    return new vm.SyntheticModule(Object.keys(api), function () {
      for (const [key, value] of Object.entries(api)) this.setExport(key, value);
    }, { context });
  });
  await module.evaluate();
  const renderer = vue.createRenderer({
    createElement: () => ({}),
    insert(el, parent) { parent.child = el; el.parent = parent; },
    remove(el) { el.parent.child = null; },
    setElementText(el, value) { el.text = value; },
    patchProp(el, key, _old, value) { el[key] = value; },
    parentNode: (el) => el.parent, nextSibling: () => null,
  });
  const root = {};
  const show = (jobId) => renderer.render(vue.h(module.namespace.default, { jobId, onError: (err) => errors.push(err) }), root);
  show('first');
  return { downloads, players, revoked, errors, root, show, unmount: () => renderer.render(null, root) };
}

test('pause and resume preserve the position, and replay after the job expires uses the first Blob', async () => {
  let expired = false;
  const { root, players, downloads, revoked, errors, unmount } = await mountButton(async () => {
    if (expired) throw new Error('expired');
    return new Blob();
  });
  await root.child.onClick();
  await vue.nextTick();
  assert.match(root.child.text, /暂停/);
  const player = players[0];
  player.currentTime = 4;
  await root.child.onClick();
  assert.equal(player.paused, true);
  assert.match(root.child.text, /继续/);
  await root.child.onClick();
  assert.equal(player.currentTime, 4);
  player.finish();
  await vue.nextTick();
  assert.match(root.child.text, /重听/);
  expired = true;
  await root.child.onClick();
  assert.equal(player.currentTime, 0);
  assert.equal(player.paused, false);
  assert.equal(downloads.length, 1);
  assert.deepEqual(errors, []);
  assert.deepEqual(revoked, []);
  unmount();
  assert.deepEqual(revoked, ['blob:clip-1']);
  assert.equal(player.paused, true);
});

test('changing jobs or unmounting aborts pending downloads and ignores late responses', async () => {
  const pending = new Map();
  const { root, downloads, players, revoked, errors, show, unmount } = await mountButton(
    (id) => new Promise((resolve) => pending.set(id, resolve)),
  );
  const first = root.child.onClick();
  await vue.nextTick();
  assert.equal(root.child.disabled, true);
  await root.child.onClick();
  assert.equal(downloads.length, 1);
  show('second');
  assert.equal(downloads[0].signal.aborted, true);
  const second = root.child.onClick();
  pending.get('second')(new Blob());
  await second;
  pending.get('first')(new Blob());
  await first;
  assert.equal(players.length, 1);
  show('third');
  assert.deepEqual(revoked, ['blob:clip-2']);
  assert.equal(players[0].paused, true);
  const third = root.child.onClick();
  unmount();
  assert.equal(downloads[2].signal.aborted, true);
  pending.get('third')(new Blob());
  await third;
  assert.equal(players.length, 1);
  assert.deepEqual(errors, []);
});

test('a failed download can be retried and a playback rejection retains the downloaded clip', async () => {
  let ready = false;
  const { root, players, downloads, revoked, errors, unmount } = await mountButton(async () => {
    if (!ready) throw new Error('unavailable');
    return new Blob();
  });
  await root.child.onClick();
  assert.deepEqual(errors, ['unavailable']);
  ready = true;
  await root.child.onClick();
  players[0].finish();
  const play = players[0].play;
  players[0].play = async () => { throw new Error('playback blocked'); };
  await root.child.onClick();
  players[0].play = play;
  await root.child.onClick();
  assert.equal(players[0].paused, false);
  assert.equal(downloads.length, 2);
  assert.deepEqual(errors, ['unavailable', 'playback blocked']);
  assert.deepEqual(revoked, []);
  unmount();
});
