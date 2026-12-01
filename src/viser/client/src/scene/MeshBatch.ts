import * as THREE from "three";
import { CulledInstances } from "./CulledInstances";

/** How a source is drawn as part of a batch. */
export type InstanceAppearance = {
  color: number;
  scale: [number, number, number];
};

/** Root object for a scene node that may be drawn as part of a batch. */
export class InstanceSource extends THREE.Group {
  batch: MeshBatch | null = null;
  /** Index in the batch, or -1 if this source isn't displayed. */
  batchIndex = -1;
  appearance: InstanceAppearance | null = null;
  /** Whether this source and all of its ancestors are visible. */
  displayed = false;

  setDisplayed(displayed: boolean): void {
    if (this.displayed === displayed) return;
    this.displayed = displayed;
    this.batch?.update(this);
  }

  updateMatrixWorld(force?: boolean): void {
    const changed = this.matrixWorldNeedsUpdate || force;
    super.updateMatrixWorld(force);
    if (changed) this.batch?.update(this);
  }
}

/** Distance of the furthest point from a geometry's origin. */
function geometryRadius(geometry: THREE.BufferGeometry): number {
  if (geometry.boundingSphere === null) geometry.computeBoundingSphere();
  const { center, radius } = geometry.boundingSphere!;
  return center.length() + radius;
}

/** Furthest that an instance can be from the origin of its batch, relative to its
 * radius. Instances are stored in single precision, relative to the origin: this
 * keeps errors below 0.1% of the size of an object. */
const MAX_RELATIVE_DISTANCE = 8192;

const tempMatrix = /* @__PURE__ */ new THREE.Matrix4();
const tempVector = /* @__PURE__ */ new THREE.Vector3();
const tempColor = /* @__PURE__ */ new THREE.Color();

/** Draws sources that only differ in their transform, scale, and color. They're
 * drawn in the order that they were created, which matters for ones that are in the
 * same place. */
export class MeshBatch {
  readonly object = new THREE.Group();
  /** Set if sources are too far apart to be drawn precisely. */
  isSparse = false;
  private readonly members = new Set<InstanceSource>();
  private instances: CulledInstances | null = null;
  private readonly radius: number;
  /** Set when sources need to be assigned to different indices. */
  private needsRebuild = false;
  /** Set when members aren't in order of creation. */
  private needsSort = false;
  /** Set when there's a source that's too far from the origin. */
  private isFar = false;
  private lastId = -1;

  constructor(
    private readonly geometry: THREE.BufferGeometry,
    private readonly material: THREE.Material,
    private readonly castShadow: boolean,
    private readonly receiveShadow: boolean,
  ) {
    this.radius = geometryRadius(geometry);
  }

  add(source: InstanceSource): void {
    source.batch = this;
    source.batchIndex = -1;
    this.members.add(source);
    if (source.id < this.lastId) this.needsSort = true;
    else this.lastId = source.id;
    if (source.displayed) this.needsRebuild = true;
  }

  remove(source: InstanceSource): void {
    this.members.delete(source);
    if (source.batchIndex !== -1) this.needsRebuild = true;
    source.batchIndex = -1;
    source.batch = null;
  }

  /** Should be called when anything about a source has changed. */
  update(source: InstanceSource): void {
    if (source.displayed !== (source.batchIndex !== -1))
      this.needsRebuild = true;
    else if (source.displayed && !this.needsRebuild) this.write(source);
  }

  /** Called before each render, after world matrices have been updated. */
  flush(): void {
    if (this.needsRebuild || this.isFar) this.rebuild();
    if (this.isFar) {
      // Moves the origin.
      this.rebuild();
      this.isSparse = this.isFar;
    }
    this.instances?.beginRender();
  }

  private rebuild(): void {
    this.needsRebuild = false;
    if (this.needsSort) {
      this.needsSort = false;
      const sorted = [...this.members].sort((a, b) => a.id - b.id);
      this.members.clear();
      sorted.forEach((source) => this.members.add(source));
    }

    const displayed: InstanceSource[] = [];
    this.members.forEach((source) => {
      source.batchIndex = source.displayed ? displayed.length : -1;
      if (source.displayed) displayed.push(source);
    });

    if (this.instances === null || this.isFar) {
      this.isFar = false;
      const { position } = this.object;
      position.set(0, 0, 0);
      displayed.forEach(({ matrixWorld }) =>
        position.addScaledVector(
          tempVector.setFromMatrixPosition(matrixWorld),
          1 / displayed.length,
        ),
      );
      if (!Number.isFinite(position.length())) position.set(0, 0, 0);
      this.object.updateMatrixWorld(true);
    }

    let { instances } = this;
    if (instances === null || displayed.length > instances.capacity) {
      let capacity = 16;
      while (capacity < displayed.length) capacity *= 2;
      this.object.clear();
      instances?.dispose();
      instances = new CulledInstances(this.geometry, this.material, capacity);
      instances.castShadow = this.castShadow;
      instances.receiveShadow = this.receiveShadow;
      this.object.add(instances);
      this.object.updateMatrixWorld(true);
      this.instances = instances;
    }
    displayed.forEach((source) => this.write(source));
    instances.count = displayed.length;
    instances.markAllDirty();
  }

  /** Write a source's contents to the buffers. */
  private write(source: InstanceSource): void {
    const { matrices, colors, spheres } = this.instances!;
    const { batchIndex } = source;
    const { color, scale } = source.appearance!;
    tempMatrix.copy(source.matrixWorld).scale(tempVector.fromArray(scale));
    const { elements } = tempMatrix;

    // Frobenius norm: an upper bound for the largest singular value, including
    // when matrices have shear.
    let scaleSq = 0;
    for (let i = 0; i < 11; i++)
      if (i % 4 !== 3) scaleSq += elements[i] * elements[i];
    const radius = Math.sqrt(scaleSq) * this.radius;
    spheres.set(
      // Margin for roundoff.
      [elements[12], elements[13], elements[14], radius * 1.001],
      batchIndex * 4,
    );

    // This needs to be in double precision. Comparisons are false if there are
    // NaNs, which aren't worth moving for.
    const { position } = this.object;
    elements[12] -= position.x;
    elements[13] -= position.y;
    elements[14] -= position.z;
    const distance = Math.hypot(elements[12], elements[13], elements[14]);
    if (radius > 0 && distance > radius * MAX_RELATIVE_DISTANCE)
      this.isFar = true;

    tempMatrix.toArray(matrices, batchIndex * 16);
    tempColor.setHex(color).toArray(colors, batchIndex * 3);
    this.instances!.markDirty(batchIndex);
  }

  dispose(): void {
    this.object.clear();
    this.instances?.dispose();
    this.material.dispose();
  }
}
