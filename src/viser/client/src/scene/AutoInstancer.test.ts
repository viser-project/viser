import { describe, expect, it, vi } from "vitest";
import * as THREE from "three";
import { InstancedMesh2 } from "../vendor/instanced-mesh/index.js";
import { AutoInstancer } from "./AutoInstancer";
import { InstanceAppearance, InstanceSource, MeshBatch } from "./MeshBatch";

function makeSource(x: number, appearance: InstanceAppearance): InstanceSource {
  const source = new InstanceSource();
  source.matrixAutoUpdate = false;
  source.position.x = x;
  source.updateMatrix();
  source.appearance = appearance;
  source.displayed = true;
  source.updateMatrixWorld();
  return source;
}

const renderer = {
  getContext: () => ({
    createBuffer: () => ({}),
    deleteBuffer: () => undefined,
    bindBuffer: () => undefined,
    bufferData: () => undefined,
  }),
} as unknown as THREE.WebGLRenderer;

function getMesh(batch: MeshBatch): InstancedMesh2 {
  expect(batch.object.children.length).toBe(1);
  return batch.object.children[0] as InstancedMesh2;
}

/** Positions that a mesh batch draws, sorted. */
function drawnPositions(batch: MeshBatch): number[] {
  batch.flush(renderer);
  const matrix = new THREE.Matrix4();
  const out: number[] = [];
  const mesh = getMesh(batch);
  for (let i = 0; i < mesh.instancesCount; i++) {
    mesh.getMatrixAt(i, matrix);
    out.push(matrix.elements[12] + batch.object.position.x);
  }
  return out.sort((a, b) => a - b).map((x) => Math.round(x * 1e4) / 1e4);
}

const meshAppearance: InstanceAppearance = {
  color: 0xff0000,
  scale: [1, 2, 3],
};
const makeMeshBatch = () =>
  new MeshBatch(
    new THREE.BoxGeometry(),
    new THREE.MeshBasicMaterial(),
    true,
    false,
  );

describe("AutoInstancer", () => {
  it("only batches large groups, with hysteresis", () => {
    const instancer = new AutoInstancer();
    const entry = instancer.getEntry("key", makeMeshBatch);
    const listener = vi.fn();
    entry.subscribe(listener);
    const sources = Array.from({ length: 64 }, (_, i) =>
      makeSource(i, meshAppearance),
    );

    sources.slice(0, 63).forEach((source) => entry.add(source));
    expect(entry.isActive()).toBe(false);
    expect(instancer.group.children.length).toBe(0);

    entry.add(sources[63]);
    expect(entry.isActive()).toBe(true);
    expect(listener).toHaveBeenCalledTimes(1);
    expect(instancer.group.children.length).toBe(1);

    sources.slice(0, 32).forEach((source) => entry.remove(source));
    expect(entry.isActive()).toBe(true);
    entry.remove(sources[32]);
    expect(entry.isActive()).toBe(false);
    expect(listener).toHaveBeenCalledTimes(2);
    expect(instancer.group.children.length).toBe(0);
    expect(sources[40].batch).toBe(null);

    // Entries are forgotten when they're empty.
    sources.slice(33).forEach((source) => entry.remove(source));
    expect(instancer.getEntry("key", makeMeshBatch)).not.toBe(entry);
  });

  it("stops batching sources that are too spread out", () => {
    vi.useFakeTimers();
    const instancer = new AutoInstancer();
    const entry = instancer.getEntry("key", makeMeshBatch);
    const sources = Array.from({ length: 100 }, (_, i) =>
      makeSource(i, meshAppearance),
    );
    sources.forEach((source) => entry.add(source));
    instancer.flush(renderer);
    expect(entry.isActive()).toBe(true);

    sources.forEach((source, i) => {
      source.position.x = i * 1e6;
      source.updateMatrix();
      source.updateMatrixWorld();
    });
    const listener = vi.fn();
    entry.subscribe(listener);
    instancer.flush(renderer);
    // Drawn by the batch until members had time to draw themselves.
    expect(entry.isActive()).toBe(false);
    expect(listener).toHaveBeenCalledTimes(1);
    expect(instancer.group.children.length).toBe(1);
    sources[0].setDisplayed(false);
    entry.remove(sources[1]);
    instancer.flush(renderer);
    expect(instancer.group.children.length).toBe(1);
    vi.runAllTimers();
    vi.useRealTimers();
    instancer.flush(renderer);
    expect(instancer.group.children.length).toBe(0);
    expect(sources[2].batch).toBe(null);

    entry.add(sources[1]);
    instancer.flush(renderer);
    expect(entry.isActive()).toBe(false);

    // Tried again when there are a lot more.
    const more = Array.from({ length: 100 }, (_, i) =>
      makeSource(i, meshAppearance),
    );
    more.forEach((source) => entry.add(source));
    expect(entry.isActive()).toBe(true);
    more.forEach((source) => entry.remove(source));
    sources.forEach((source) => entry.remove(source));
    expect(instancer.getEntry("key", makeMeshBatch)).not.toBe(entry);
  });
});

describe("MeshBatch", () => {
  it("tracks displayed sources through growth, hiding, and removal", () => {
    const batch = makeMeshBatch();
    const sources = Array.from({ length: 300 }, (_, i) =>
      makeSource(i, meshAppearance),
    );
    sources.forEach((source) => batch.add(source));
    const all = sources.map((_, i) => i);
    expect(drawnPositions(batch)).toEqual(all);

    sources.filter((_, i) => i % 3 === 0).forEach((s) => s.setDisplayed(false));
    expect(drawnPositions(batch)).toEqual(all.filter((i) => i % 3 !== 0));

    sources.filter((_, i) => i % 5 === 0).forEach((s) => batch.remove(s));
    expect(drawnPositions(batch)).toEqual(
      all.filter((i) => i % 3 !== 0 && i % 5 !== 0),
    );

    sources.filter((_, i) => i % 3 === 0).forEach((s) => s.setDisplayed(true));
    expect(drawnPositions(batch)).toEqual(all.filter((i) => i % 5 !== 0));
  });

  it("follows transforms of sources and their parents", () => {
    const batch = makeMeshBatch();
    const parent = new THREE.Group();
    const source = makeSource(1, meshAppearance);
    parent.add(source);
    batch.add(source);
    parent.position.x = 10;
    parent.updateMatrixWorld();
    expect(drawnPositions(batch)).toEqual([11]);

    source.position.x = 2;
    source.updateMatrix();
    parent.updateMatrixWorld();
    expect(drawnPositions(batch)).toEqual([12]);

    // Moving while hidden.
    source.setDisplayed(false);
    source.position.x = 3;
    source.updateMatrix();
    parent.updateMatrixWorld();
    expect(drawnPositions(batch)).toEqual([]);
    source.setDisplayed(true);
    expect(drawnPositions(batch)).toEqual([13]);
  });

  it("applies scale and color", () => {
    const batch = makeMeshBatch();
    const source = makeSource(0, meshAppearance);
    batch.add(source);
    batch.flush(renderer);
    const mesh = getMesh(batch);
    const matrix = new THREE.Matrix4();
    const color = new THREE.Color();
    mesh.getMatrixAt(0, matrix);
    mesh.getColorAt(0, color);
    expect(new THREE.Vector3().setFromMatrixScale(matrix).toArray()).toEqual([
      1, 2, 3,
    ]);
    expect(color.getHex()).toBe(0xff0000);

    source.appearance = {
      color: 0x00ff00,
      scale: [1, 1, 1],
    };
    batch.update(source);
    batch.flush(renderer);
    expect(getMesh(batch)).toBe(mesh);
    mesh.getColorAt(0, color);
    expect(color.getHex()).toBe(0x00ff00);
  });
});

describe("GPU resources", () => {
  it("are freed", () => {
    const batch = makeMeshBatch();
    batch.add(makeSource(0, meshAppearance));
    batch.flush(renderer);
    const mesh = getMesh(batch);
    const onDispose = vi.fn();
    // @ts-ignore Not in the event map.
    mesh.addEventListener("dispose", onDispose);
    mesh.geometry.addEventListener("dispose", onDispose);
    batch.dispose();
    expect(onDispose).toHaveBeenCalledTimes(2);
  });

  it("are only uploaded when there are changes", () => {
    const batch = makeMeshBatch();
    const source = makeSource(1, meshAppearance);
    batch.add(source);
    batch.flush(renderer);
    source.updateMatrixWorld(true);
    const write = vi.spyOn(getMesh(batch), "setMatrixAt");
    for (let i = 0; i < 3; i++) {
      source.updateMatrixWorld(true);
      batch.flush(renderer);
    }
    expect(write).toHaveBeenCalledTimes(0);
    source.position.x = 2;
    source.updateMatrix();
    source.updateMatrixWorld(true);
    expect(write).toHaveBeenCalledTimes(1);
  });
});

describe("draw order", () => {
  it("is unaffected by hiding, showing, and removing", () => {
    const batch = makeMeshBatch();
    const sources = Array.from({ length: 20 }, (_, i) =>
      makeSource(i, meshAppearance),
    );
    sources.forEach((source) => batch.add(source));
    const order = () => {
      batch.flush(renderer);
      return sources
        .filter((s) => s.batchIndex !== -1)
        .sort((a, b) => a.batchIndex - b.batchIndex)
        .map((s) => s.position.x);
    };
    sources.slice(0, 10).forEach((s) => s.setDisplayed(false));
    expect(order()).toEqual([10, 11, 12, 13, 14, 15, 16, 17, 18, 19]);
    sources.slice(0, 10).forEach((s) => s.setDisplayed(true));
    batch.remove(sources[5]);
    expect(order()).toEqual(sources.map((_, i) => i).filter((i) => i !== 5));
  });
});

describe("precision", () => {
  const FAR = 4_100_000.3;

  /** Largest error of what's drawn. */
  function maxError(batch: MeshBatch, sources: InstanceSource[]): number {
    batch.flush(renderer);
    batch.object.updateMatrixWorld();
    const mesh = getMesh(batch);
    expect(mesh.instancesCount).toBe(sources.length);
    const matrix = new THREE.Matrix4();
    return Math.max(
      ...sources.map((source, i) => {
        mesh.getMatrixAt(i, matrix);
        matrix.premultiply(mesh.matrixWorld);
        return Math.abs(matrix.elements[12] - source.matrixWorld.elements[12]);
      }),
    );
  }
  function move(source: InstanceSource, x: number) {
    source.position.x = x;
    source.updateMatrix();
    source.updateMatrixWorld();
  }

  it("is preserved far from the origin, and when sources move together", () => {
    const batch = makeMeshBatch();
    const sources = Array.from({ length: 100 }, (_, i) =>
      makeSource(FAR + i, meshAppearance),
    );
    sources.forEach((source) => batch.add(source));
    expect(maxError(batch, sources)).toBeLessThan(1e-5);
    sources.forEach((source, i) => move(source, i - FAR));
    expect(maxError(batch, sources)).toBeLessThan(1e-5);
    expect(batch.isSparse).toBe(false);
  });

  it("is relative to the size of objects", () => {
    for (const scale of [1, 1000]) {
      const batch = makeMeshBatch();
      for (let i = 0; i < 100; i++)
        batch.add(
          makeSource(i * 1e3, { color: 0, scale: [scale, scale, scale] }),
        );
      batch.flush(renderer);
      expect(batch.isSparse).toBe(scale === 1);
    }
  });

  it("ignores sources that aren't displayed or don't have a size", () => {
    const batch = makeMeshBatch();
    batch.flush(renderer);
    const hidden = makeSource(FAR, meshAppearance);
    batch.add(hidden);
    hidden.setDisplayed(false);
    batch.flush(renderer);
    batch.add(makeSource(0, meshAppearance));
    batch.add(makeSource(FAR, { color: 0, scale: [0, 0, 0] }));
    batch.add(makeSource(NaN, meshAppearance));
    batch.flush(renderer);
    expect(batch.isSparse).toBe(false);
    hidden.setDisplayed(true);
    batch.flush(renderer);
    expect(batch.isSparse).toBe(true);
  });
});
