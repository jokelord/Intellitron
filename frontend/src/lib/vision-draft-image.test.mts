import assert from 'node:assert/strict';
import test from 'node:test';
import * as imageTools from './vision-draft-image.ts';

test('a draft camera rotation swaps dimensions, encodes JPEG, and resets to original bytes after four turns', async (t) => {
  const original = 'data:image/jpeg;base64,b3JpZ2luYWw=';
  const fakeImage = {src: '', naturalWidth: 640, naturalHeight: 480, decode: async () => undefined};
  const translations: [number, number][] = [];
  const angles: number[] = [];
  const canvas = {
    width: 0,
    height: 0,
    getContext: () => ({
      translate: (x: number, y: number) => translations.push([x, y]),
      rotate: (angle: number) => angles.push(angle),
      drawImage: (image: unknown, x: number, y: number) => assert.deepEqual([image, x, y], [fakeImage, -320, -240]),
    }),
    toBlob(callback: (blob: Blob) => void, mime: string, quality: number) {
      assert.equal(mime, 'image/jpeg');
      assert.equal(quality, 0.9);
      callback(new Blob(['rotated'], {type: mime}));
    },
  };
  const originals = Object.fromEntries(['Image', 'document', 'FileReader'].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]));
  Object.defineProperties(globalThis, {
    Image: {configurable: true, writable: true, value: class { constructor() { return fakeImage; } }},
    document: {configurable: true, writable: true, value: {createElement: () => canvas}},
    FileReader: {configurable: true, writable: true, value: class {
      result = 'data:image/jpeg;base64,cm90YXRlZA==';
      onload?: () => void;
      readAsDataURL() { this.onload?.(); }
    }},
  });
  t.after(() => {
    for (const [key, descriptor] of Object.entries(originals)) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    }
  });

  const signal = new AbortController().signal;
  assert.equal(await imageTools.rotateDraftCameraPhoto(original, 1, 1000, signal), 'data:image/jpeg;base64,cm90YXRlZA==');
  assert.equal(fakeImage.src, original);
  assert.deepEqual([canvas.width, canvas.height], [480, 640]);
  assert.deepEqual(translations, [[240, 320]]);
  assert.deepEqual(angles, [-Math.PI / 2]);
  assert.equal(await imageTools.rotateDraftCameraPhoto(original, 0, 1000, signal), original);
  await assert.rejects(imageTools.rotateDraftCameraPhoto(original, 2, 1, signal), /超过大小限制/);
});
