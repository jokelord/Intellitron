import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { HostElement, createRouteRenderer } from '../lib/conversation/route-renderer.cjs';
import { installTask6TypeScriptHook } from '../lib/vision-automation/react-component-renderer.cjs';

const require = createRequire(import.meta.url);
installTask6TypeScriptHook(fileURLToPath(new URL('../..', import.meta.url)));
const React = require('react');
const ImageLightbox = require('./ImageLightbox.tsx').default;

function mountLightbox(t) {
  const renderer = createRouteRenderer(null);
  Object.assign(HostElement.prototype, {
    showModal() { this.open = true; },
    close() { this.open = false; },
  });
  t.after(() => {
    renderer.unmount();
    delete HostElement.prototype.showModal;
    delete HostElement.prototype.close;
  });

  const picture = (src) => React.createElement(ImageLightbox, {
    src,
    onClose: () => renderer.update(picture(null)),
  });
  return { renderer, open: (src) => renderer.update(picture(src)) };
}

test('lightbox zooms the opened image within bounds and fits each newly opened image', (t) => {
  const { renderer, open } = mountLightbox(t);
  const findControl = (label) => renderer.findOne((node) => (
    node.type === 'button' && node.props['aria-label'] === label
  ));
  const currentImage = () => renderer.findOne((node) => node.type === 'img');
  const dialog = () => renderer.findOne((node) => node.props.role === 'dialog');
  const zoomPercentage = () => renderer.text(findControl('重置缩放'));
  const viewport = () => renderer.findOne((node) => node.props['aria-label'] === '图片区域');
  const wheel = (target, deltaY, deltaX = 0, shiftKey = false) => {
    const event = Object.assign(new Event('wheel', { cancelable: true }), { deltaX, deltaY, shiftKey });
    renderer.act(() => target.dispatchEvent(event));
    return event.defaultPrevented;
  };

  open('camera-image.jpg');
  assert.equal(dialog().open, true);
  assert.equal(zoomPercentage(), '100%');
  renderer.act(() => currentImage().props.onLoad({
    currentTarget: { naturalWidth: 1600, naturalHeight: 900 },
  }));
  const fittedWidth = currentImage().props.style.width;
  assert.equal(wheel(viewport(), -100), true);
  assert.equal(zoomPercentage(), '125%');
  assert.notEqual(currentImage().props.style.width, fittedWidth);
  assert.equal(wheel(viewport(), 100), true);
  assert.equal(zoomPercentage(), '100%');
  assert.equal(wheel(viewport(), -100, 0, true), false);
  assert.equal(wheel(viewport(), -5, -100), false);
  assert.equal(zoomPercentage(), '100%');
  renderer.click(findControl('放大'));
  assert.equal(zoomPercentage(), '125%');
  assert.notEqual(currentImage().props.style.width, fittedWidth);
  renderer.click(findControl('缩小'));
  assert.equal(zoomPercentage(), '100%');
  assert.equal(currentImage().props.style.width, fittedWidth);
  for (let count = 0; count < 2; count++) renderer.click(findControl('缩小'));
  assert.equal(zoomPercentage(), '50%');
  assert.equal(findControl('缩小').props.disabled, true);
  renderer.click(findControl('重置缩放'));
  assert.equal(zoomPercentage(), '100%');
  for (let count = 0; count < 12; count++) renderer.click(findControl('放大'));
  assert.equal(zoomPercentage(), '400%');
  assert.equal(findControl('放大').props.disabled, true);

  open('another-camera-image.jpg');
  assert.equal(currentImage().props.src, 'another-camera-image.jpg');
  assert.equal(zoomPercentage(), '100%');
  const openedViewport = viewport();
  renderer.click(findControl('放大'));
  renderer.click(findControl('关闭图片预览'));
  assert.equal(renderer.findAll((node) => node.props.role === 'dialog').length, 0);
  assert.equal(wheel(openedViewport, -100), false);
  open('another-camera-image.jpg');
  assert.equal(zoomPercentage(), '100%');
  const openedDialog = dialog();
  renderer.act(() => openedDialog.props.onCancel({ preventDefault() {} }));
  assert.equal(openedDialog.open, false);
  assert.equal(renderer.findAll((node) => node.props.role === 'dialog').length, 0);
});

test('middle-button drag pans the overflowing image until release, cancellation, or lost capture', (t) => {
  const { renderer, open } = mountLightbox(t);
  open('camera-image.jpg');
  const viewport = renderer.findOne((node) => node.props['aria-label'] === '图片区域');
  let capturedPointer = null;
  viewport.setPointerCapture = (pointerId) => { capturedPointer = pointerId; };
  viewport.hasPointerCapture = (pointerId) => capturedPointer === pointerId;
  viewport.releasePointerCapture = (pointerId) => {
    assert.equal(capturedPointer, pointerId);
    capturedPointer = null;
  };
  const emit = (handler, overrides = {}) => {
    const event = {
      pointerId: 7,
      button: 1,
      buttons: 4,
      clientX: 40,
      clientY: 50,
      currentTarget: viewport,
      defaultPrevented: false,
      propagationStopped: false,
      preventDefault() { this.defaultPrevented = true; },
      stopPropagation() { this.propagationStopped = true; },
      ...overrides,
    };
    renderer.act(() => viewport.props[handler]?.(event));
    return event;
  };

  assert.equal(emit('onPointerDown').defaultPrevented, true);
  assert.equal(capturedPointer, null);
  viewport.scrollWidth = 360;
  viewport.scrollHeight = 400;
  viewport.scrollLeft = 35;
  viewport.scrollTop = 70;

  assert.equal(emit('onPointerDown', { button: 0, buttons: 1 }).defaultPrevented, false);
  assert.equal(capturedPointer, null);
  assert.equal(emit('onPointerDown').defaultPrevented, true);
  assert.equal(capturedPointer, 7);
  assert.match(viewport.props.className, /cursor-grabbing/);
  emit('onPointerMove', { pointerId: 8, clientX: 10, clientY: 30 });
  assert.deepEqual([viewport.scrollLeft, viewport.scrollTop], [35, 70]);
  emit('onPointerMove', { clientX: 20, clientY: 25 });
  assert.deepEqual([viewport.scrollLeft, viewport.scrollTop], [55, 95]);
  emit('onPointerMove', { clientX: 26, clientY: 32 });
  assert.deepEqual([viewport.scrollLeft, viewport.scrollTop], [49, 88]);

  for (const end of ['onPointerUp', 'onPointerCancel', 'onLostPointerCapture']) {
    if (end === 'onLostPointerCapture') capturedPointer = null;
    emit(end, { buttons: 0 });
    assert.equal(capturedPointer, null);
    assert.doesNotMatch(viewport.props.className, /cursor-grabbing/);
    emit('onPointerMove', { clientX: 300, clientY: 310 });
    assert.deepEqual([viewport.scrollLeft, viewport.scrollTop], [49, 88]);
    emit('onPointerDown');
  }
  emit('onPointerMove', { buttons: 0, clientX: 300, clientY: 310 });
  assert.equal(capturedPointer, null);
  assert.doesNotMatch(viewport.props.className, /cursor-grabbing/);
  assert.equal(emit('onMouseDown').defaultPrevented, true);
  const auxClick = emit('onAuxClick');
  assert.equal(auxClick.defaultPrevented, true);
  assert.equal(auxClick.propagationStopped, true);
});
