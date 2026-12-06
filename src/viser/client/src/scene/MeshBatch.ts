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
  private readonly lastMatrixWorld = new THREE.Matrix4();

  setDisplayed(displayed: boolean): void {
    if (this.displayed === displayed) return;
    this.displayed = displayed;
    this.batch?.update(this);
  }

  updateMatrixWorld(force?: boolean): void {
    super.updateMatrixWorld(force);
    if (this.batch === null || this.lastMatrixWorld.equals(this.matrixWorld))
      return;
    this.lastMatrixWorld.copy(this.matrixWorld);
    this.batch.update(this);
  }
}

/** Furthest that an instance can be from the origin, relative to its size. Instances
 * are stored in single precision: this keeps errors below 0.1%. */
const MAX_RELATIVE_DISTANCE = 16384;

const tempMatrix = /* @__PURE__ */ new THREE.Matrix4();
const tempVector = /* @__PURE__ */ new THREE.Vector3();
const tempColor = /* @__PURE__ */ new THREE.Color();

/** Draws sources that only differ in their transform, scale, and color. They're
 * drawn in the order that they were created, which matters for ones that are in the
 * same place. */
export class MeshBatch {
  readonly object = new THREE.Group();
  /** Set if there's a source that's too far away to be drawn precisely. */
  isImprecise = false;
  private readonly members = new Set<InstanceSource>();
  private instances: CulledInstances | null = null;
  /** Set when sources need to be assigned to different indices. */
  private needsRebuild = false;
  /** Set when members aren't in order of creation. */
  private needsSort = false;
  private lastId = -1;

  constructor(
    private readonly geometry: THREE.BufferGeometry,
    private readonly material: THREE.Material,
    private readonly castShadow: boolean,
    private readonly receiveShadow: boolean,
  ) {
    if (geometry.boundingSphere === null) geometry.computeBoundingSphere();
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
    if (this.needsRebuild) this.rebuild();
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
      this.instances = instances;
    }
    instances.count = displayed.length;
    displayed.forEach((source) => this.write(source));
  }

  /** Write a source's contents to the buffers. */
  private write(source: InstanceSource): void {
    const { color, scale } = source.appearance!;
    tempMatrix.copy(source.matrixWorld).scale(tempVector.fromArray(scale));
    tempVector.setFromMatrixScale(tempMatrix);
    const size =
      this.geometry.boundingSphere!.radius *
      Math.min(tempVector.x, tempVector.y, tempVector.z);
    const distance = tempVector.setFromMatrixPosition(tempMatrix).length();
    // False if there are NaNs, which can't be drawn either way.
    if (size > 0 && distance > size * MAX_RELATIVE_DISTANCE)
      this.isImprecise = true;
    this.instances!.setInstance(
      source.batchIndex,
      tempMatrix,
      tempColor.setHex(color),
    );
  }

  dispose(): void {
    this.object.clear();
    this.instances?.dispose();
    this.material.dispose();
  }
}
