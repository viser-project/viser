import * as THREE from "three";

const tempSphere = /* @__PURE__ */ new THREE.Sphere();

/** Instances that are in view of a camera or light. */
class View {
  readonly mesh: THREE.InstancedMesh;
  /** Indices of the instances that are drawn. */
  private readonly drawn: Uint32Array;
  private version = -1;

  constructor(private readonly instances: CulledInstances) {
    const { geometry, material, capacity, castShadow, receiveShadow } =
      instances;
    const mesh = new THREE.InstancedMesh(geometry, material, capacity);
    mesh.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
    mesh.instanceColor = new THREE.InstancedBufferAttribute(
      new Float32Array(3 * capacity),
      3,
    );
    mesh.count = 0;
    mesh.castShadow = castShadow;
    mesh.receiveShadow = receiveShadow;
    mesh.frustumCulled = false;
    mesh.boundingSphere = new THREE.Sphere(); // Only used for sorting.
    this.mesh = mesh;
    this.drawn = new Uint32Array(capacity);
  }

  update(frustum: THREE.Frustum): void {
    const { mesh, drawn } = this;
    const { matrices, colors, spheres, count, version } = this.instances;
    let changed = this.version !== version;
    this.version = version;

    let numDrawn = 0;
    for (let i = 0; i < count; i++) {
      tempSphere.center.fromArray(spheres, 4 * i);
      tempSphere.radius = spheres[4 * i + 3];
      if (!frustum.intersectsSphere(tempSphere)) continue;
      if (drawn[numDrawn] !== i) {
        drawn[numDrawn] = i;
        changed = true;
      }
      numDrawn += 1;
    }
    if (numDrawn > mesh.count) changed = true;
    mesh.count = numDrawn;

    if (!changed) return;
    const instanceMatrix = mesh.instanceMatrix.array;
    const instanceColor = mesh.instanceColor!.array;
    for (let i = 0; i < numDrawn; i++) {
      const index = drawn[i];
      for (let j = 0; j < 16; j++)
        instanceMatrix[16 * i + j] = matrices[16 * index + j];
      for (let j = 0; j < 3; j++)
        instanceColor[3 * i + j] = colors[3 * index + j];
    }
    mesh.instanceMatrix.needsUpdate = true;
    mesh.instanceColor!.needsUpdate = true;
  }
}

/** Draws instances of a mesh, in order. Unlike THREE.InstancedMesh, ones that are
 * out of view are culled.
 *
 * Before three.js draws an object for a camera or light, it calls
 * `intersectsFrustum()`. That's when we choose which instances to draw, and replace
 * this object with a child that draws them. Cameras and lights can't share one,
 * because three.js only uploads buffers once per frame. */
export class CulledInstances extends THREE.Mesh {
  readonly matrices: Float32Array;
  readonly colors: Float32Array;
  /** Bounds of each instance: center, radius. */
  readonly spheres: Float64Array;
  count = 0;
  /** Incremented when an instance changes. */
  version = 0;
  private readonly views: View[] = [];
  private numViewsUsed = 0;

  constructor(
    geometry: THREE.BufferGeometry,
    material: THREE.Material,
    readonly capacity: number,
  ) {
    super(geometry, material);
    if (geometry.boundingSphere === null) geometry.computeBoundingSphere();
    this.matrices = new Float32Array(16 * capacity);
    this.colors = new Float32Array(3 * capacity);
    this.spheres = new Float64Array(4 * capacity);
  }

  setInstance(index: number, matrix: THREE.Matrix4, color: THREE.Color): void {
    this.version += 1;
    matrix.toArray(this.matrices, 16 * index);
    color.toArray(this.colors, 3 * index);
    tempSphere.copy(this.geometry.boundingSphere!).applyMatrix4(matrix);
    tempSphere.center.toArray(this.spheres, 4 * index);
    this.spheres[4 * index + 3] = tempSphere.radius;
  }

  /** Should be called before each render. */
  beginRender(): void {
    // Free what wasn't needed for the last render. Lights may have been removed.
    this.views.splice(this.numViewsUsed).forEach(({ mesh }) => mesh.dispose());
    this.numViewsUsed = 0;
    this.children = [];
  }

  intersectsFrustum(frustum: THREE.Frustum): boolean {
    const i = this.numViewsUsed++;
    if (i === this.views.length) this.views.push(new View(this));
    const view = this.views[i];
    view.update(frustum);
    this.children = view.mesh.count > 0 ? [view.mesh] : [];
    return false;
  }

  /** Frees buffers, but not the geometry or material. */
  dispose(): void {
    this.views.forEach(({ mesh }) => mesh.dispose());
  }
}
