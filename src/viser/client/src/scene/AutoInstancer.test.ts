import { describe, expect, it, vi } from "vitest";
import * as THREE from "three";
import { AutoInstancer } from "./AutoInstancer";
import { CulledInstances } from "./CulledInstances";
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

/** Contains everything. */
const everything = new THREE.Frustum();
everything.planes.forEach((plane) => plane.set(new THREE.Vector3(), Infinity));

/** What three.js would draw. */
function drawnMeshes(
  object: THREE.Object3D,
  frustum = everything,
): THREE.InstancedMesh[] {
  const out: THREE.InstancedMesh[] = [];
  const project = (child: THREE.Object3D) => {
    if (child instanceof CulledInstances)
      expect(child.intersectsFrustum(frustum)).toBe(false);
    if (child instanceof THREE.InstancedMesh) out.push(child);
    child.children.forEach(project);
  };
  project(object);
  return out;
}

/** Positions that a mesh batch draws, sorted. */
function drawnPositions(batch: MeshBatch): number[] {
  batch.flush();
  const matrix = new THREE.Matrix4();
  const out: number[] = [];
  drawnMeshes(batch.object).forEach((mesh) => {
    for (let i = 0; i < mesh.count; i++) {
      mesh.getMatrixAt(i, matrix);
      out.push(matrix.elements[12] + batch.object.position.x);
    }
  });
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
    instancer.flush();
    expect(entry.isActive()).toBe(true);

    sources.forEach((source, i) => {
      source.position.x = i * 1e6;
      source.updateMatrix();
      source.updateMatrixWorld();
    });
    const listener = vi.fn();
    entry.subscribe(listener);
    instancer.flush();
    // Drawn by the batch until members had time to draw themselves.
    expect(entry.isActive()).toBe(false);
    expect(listener).toHaveBeenCalledTimes(1);
    expect(instancer.group.children.length).toBe(1);
    sources[0].setDisplayed(false);
    entry.remove(sources[1]);
    instancer.flush();
    expect(instancer.group.children.length).toBe(1);
    vi.runAllTimers();
    vi.useRealTimers();
    instancer.flush();
    expect(instancer.group.children.length).toBe(0);
    expect(sources[2].batch).toBe(null);

    entry.add(sources[1]);
    instancer.flush();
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
    batch.flush();
    const [mesh] = drawnMeshes(batch.object);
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
    batch.flush();
    expect(drawnMeshes(batch.object)).toEqual([mesh]);
    mesh.getColorAt(0, color);
    expect(color.getHex()).toBe(0x00ff00);
  });
});

describe("culling", () => {
  it("matches a reference, across cameras and changes", () => {
    let seed = 1;
    const random = () => {
      seed = (seed * 16807) % 2147483647;
      return seed / 2147483647;
    };
    const randomPosition = (out: THREE.Vector3) =>
      out.set(random(), random(), random()).multiplyScalar(20).subScalar(10);
    const geometry = new THREE.IcosahedronGeometry(1, 3);
    const batch = new MeshBatch(
      geometry,
      new THREE.MeshBasicMaterial(),
      true,
      false,
    );
    const parent = new THREE.Group();
    parent.scale.set(1, 0.5, 2);
    parent.rotation.set(1, 2, 3);
    parent.updateMatrix();
    parent.updateMatrixWorld();
    const sources = Array.from({ length: 200 }, (_, i) => {
      const source = makeSource(i, meshAppearance);
      parent.add(source);
      randomPosition(source.position);
      source.updateMatrix();
      source.updateMatrixWorld();
      batch.add(source);
      return source;
    });
    const makeFrustum = () => {
      const camera = new THREE.PerspectiveCamera(40);
      randomPosition(camera.position);
      camera.lookAt(0, 0, 0);
      camera.updateMatrixWorld();
      return new THREE.Frustum().setFromProjectionMatrix(
        camera.projectionMatrix.clone().multiply(camera.matrixWorldInverse),
      );
    };
    const frustums = [makeFrustum(), makeFrustum(), makeFrustum()];

    // What's on the GPU, for each attribute.
    const uploaded = new Map<THREE.BufferAttribute, Float32Array>();
    const upload = (attribute: THREE.BufferAttribute) => {
      const array = attribute.array as Float32Array;
      const buffer = uploaded.get(attribute);
      if (buffer === undefined) {
        uploaded.set(attribute, array.slice());
      } else {
        attribute.updateRanges.forEach(({ start, count }) =>
          buffer.set(array.subarray(start, start + count), start),
        );
      }
      attribute.clearUpdateRanges();
    };

    const reference = new THREE.Mesh(geometry);
    const matrix = new THREE.Matrix4();
    const color = new THREE.Color();
    let numCulled = 0;
    for (let step = 0; step < 200; step++) {
      for (let i = 0; i < Math.floor(random() * 4); i++) {
        const source = sources[Math.floor(random() * 200)];
        const action = Math.floor(random() * 5);
        if (action === 0) {
          source.setDisplayed(!source.displayed);
        } else if (action === 1) {
          source.appearance = {
            color: Math.floor(random() * 0xffffff),
            scale: [random(), random(), random()],
          };
          batch.update(source);
        } else {
          randomPosition(source.position);
          source.updateMatrix();
          source.updateMatrixWorld();
        }
      }
      if (step % 10 === 0) frustums[step % 3] = makeFrustum();
      batch.flush();
      frustums.forEach((frustum) => {
        const [mesh] = drawnMeshes(batch.object, frustum);
        upload(mesh.instanceMatrix);
        upload(mesh.instanceColor!);
        const matrices = uploaded.get(mesh.instanceMatrix)!;
        const colors = uploaded.get(mesh.instanceColor!)!;
        let slot = 0;
        sources.forEach((source) => {
          const { scale, color: hex } = source.appearance!;
          reference.matrixWorld
            .copy(source.matrixWorld)
            .scale(new THREE.Vector3(...scale));
          const drawn =
            slot < mesh.count &&
            matrix
              .fromArray(matrices, slot * 16)
              .premultiply(batch.object.matrixWorld)
              .elements.every(
                (v, i) =>
                  Math.abs(v - reference.matrixWorld.elements[i]) < 1e-5,
              );
          if (!source.displayed) expect(drawn).toBe(false);
          else if (frustum.intersectsObject(reference))
            expect(drawn).toBe(true);
          else if (!drawn) numCulled += 1;
          if (!drawn) return;
          color.fromArray(colors, slot * 3);
          expect(color.getHex()).toBe(hex);
          slot += 1;
        });
        expect(mesh.count).toBe(slot);
      });
    }
    expect(numCulled / (200 * 3 * 200)).toBeGreaterThan(0.3);
  });

  it("doesn't cull when bounds are unknown", () => {
    const batch = new MeshBatch(
      new THREE.IcosahedronGeometry(1, 3),
      new THREE.MeshBasicMaterial(),
      true,
      false,
    );
    const sources = Array.from({ length: 100 }, (_, i) =>
      makeSource(i === 5 ? NaN : i, meshAppearance),
    );
    sources.forEach((source) => batch.add(source));
    const frustum = new THREE.Frustum();
    frustum.planes.forEach((plane) =>
      plane.set(new THREE.Vector3(1, 0, 0), -90),
    );
    batch.flush();
    const [mesh] = drawnMeshes(batch.object, frustum);
    // In addition to the ones at x >= 90 - radius.
    const radius =
      1.001 * Math.sqrt(1 + 4 + 9) * mesh.geometry.boundingSphere!.radius;
    expect(mesh.count).toBe(1 + 10 + Math.floor(radius));
  });

  it("isn't used when drawing is cheap", () => {
    const batch = makeMeshBatch();
    for (let i = 0; i < 100; i++) batch.add(makeSource(i, meshAppearance));
    const nothing = new THREE.Frustum();
    nothing.planes.forEach((plane) =>
      plane.set(new THREE.Vector3(), -Infinity),
    );
    batch.flush();
    expect(drawnMeshes(batch.object, nothing)[0].count).toBe(100);
  });

  it("has separate buffers for each camera, and frees them", () => {
    const batch = makeMeshBatch();
    batch.add(makeSource(0, meshAppearance));
    batch.flush();
    const meshes = [0, 1, 2].map(() => drawnMeshes(batch.object)[0]);
    expect(new Set(meshes).size).toBe(3);
    const onDispose = vi.fn();
    meshes.forEach((mesh) => mesh.addEventListener("dispose", onDispose));
    batch.flush();
    expect(drawnMeshes(batch.object)).toEqual([meshes[0]]);
    expect(onDispose).toHaveBeenCalledTimes(0);
    batch.flush();
    expect(onDispose).toHaveBeenCalledTimes(2);
    batch.flush(); // Hidden.
    batch.flush();
    expect(onDispose).toHaveBeenCalledTimes(2);
    batch.dispose();
    expect(onDispose).toHaveBeenCalledTimes(3);
  });

  it("doesn't accumulate changes when there are no renders", () => {
    const batch = makeMeshBatch();
    const source = makeSource(0, meshAppearance);
    batch.add(source);
    batch.flush();
    const [mesh] = drawnMeshes(batch.object);
    mesh.instanceColor!.clearUpdateRanges();
    for (let i = 1; i <= 1000; i++) {
      source.appearance = { ...meshAppearance, color: i };
      batch.update(source);
    }
    batch.flush();
    drawnMeshes(batch.object);
    const color = new THREE.Color();
    mesh.getColorAt(0, color);
    expect(color.getHex()).toBe(1000);
    expect(mesh.instanceColor!.updateRanges.length).toBe(1);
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
      batch.flush();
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
    batch.flush();
    batch.object.updateMatrixWorld();
    const [mesh] = drawnMeshes(batch.object);
    expect(mesh.count).toBe(sources.length);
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
      batch.flush();
      expect(batch.isSparse).toBe(scale === 1);
    }
  });

  it("ignores sources that aren't displayed or don't have a size", () => {
    const batch = makeMeshBatch();
    batch.flush();
    const hidden = makeSource(FAR, meshAppearance);
    batch.add(hidden);
    hidden.setDisplayed(false);
    batch.flush();
    batch.add(makeSource(0, meshAppearance));
    batch.add(makeSource(FAR, { color: 0, scale: [0, 0, 0] }));
    batch.add(makeSource(NaN, meshAppearance));
    batch.flush();
    expect(batch.isSparse).toBe(false);
    hidden.setDisplayed(true);
    batch.flush();
    expect(batch.isSparse).toBe(true);
  });
});
