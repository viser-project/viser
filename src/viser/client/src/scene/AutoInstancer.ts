import * as THREE from "three";
import { InstanceSource, MeshBatch } from "./MeshBatch";

/** Geometries with more vertices are drawn individually. Draw calls aren't a
 * bottleneck for them. */
export const MAX_INSTANCED_VERTICES = 4096;

/** Objects with smaller scales are drawn individually: shaders would underflow.
 * This includes mirrored ones, because front faces are determined for all
 * instances at once. */
export const MIN_INSTANCE_SCALE = 1e-12;

/** Groups of primitives are instanced when they have this many members. Below
 * this, the benefits don't outweigh the costs of an extra shader program. */
const ACTIVATE_AT = 64;
/** Hysteresis: don't flip back and forth. */
const DEACTIVATE_BELOW = 32;

/** Sources that want to be drawn together. */
export class BatchEntry {
  private readonly members = new Set<InstanceSource>();
  private readonly listeners = new Set<() => void>();
  private batch: MeshBatch | null = null;
  private active = false;
  /** Set when members were told to draw themselves, and have had time to. */
  private disposable = false;
  /** Number of members when one of them couldn't be drawn precisely. */
  private numImprecise = 0;

  constructor(
    private readonly instancer: AutoInstancer,
    private readonly key: string,
    private readonly makeBatch: () => MeshBatch,
  ) {}

  /** Whether members are currently drawn by a batch. */
  isActive = (): boolean => this.active;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  private notify(): void {
    this.listeners.forEach((listener) => listener());
  }

  add(source: InstanceSource): void {
    this.members.add(source);
    if (this.active) {
      this.batch!.add(source);
    } else if (
      this.members.size >= Math.max(ACTIVATE_AT, 2 * this.numImprecise)
    ) {
      this.disposeBatch();
      const batch = this.makeBatch();
      this.batch = batch;
      this.members.forEach((member) => batch.add(member));
      this.instancer.group.add(batch.object);
      this.active = true;
      this.notify();
    }
  }

  remove(source: InstanceSource): void {
    if (!this.members.delete(source)) return;
    this.batch?.remove(source);
    if (this.active && this.members.size < DEACTIVATE_BELOW) {
      this.disposeBatch();
      this.notify();
    }
    if (this.members.size === 0) {
      this.disposeBatch();
      this.instancer.deleteEntry(this.key);
    }
  }

  private disposeBatch(): void {
    const { batch } = this;
    this.active = false;
    this.disposable = false;
    this.batch = null;
    if (batch === null) return;
    this.members.forEach((member) => batch.remove(member));
    this.instancer.group.remove(batch.object);
    batch.dispose();
  }

  flush(renderer: THREE.WebGLRenderer): void {
    if (this.batch === null) return;
    if (this.disposable) {
      this.disposeBatch();
      return;
    }
    const { batch } = this;
    batch.flush(renderer);
    if (this.active && batch.isImprecise) {
      this.numImprecise = this.members.size;
      this.active = false;
      this.notify();
      // There may be more renders before React commits, which happens at the end
      // of this task.
      setTimeout(() => {
        this.disposable = this.batch === batch && !this.active;
      });
    }
  }
}

/** Automatically instances scene nodes that can be drawn together, when there
 * are many of them. */
export class AutoInstancer {
  /** Contains everything that's drawn by the instancer. Should be added to the
   * root of the scene. */
  readonly group = new THREE.Group();
  private readonly entries = new Map<string, BatchEntry>();

  constructor() {
    this.group.name = "autoInstancer";
  }

  /** Returns the entry for a key, which should describe everything that members
   * need to have in common. */
  getEntry(key: string, makeBatch: () => MeshBatch): BatchEntry {
    let entry = this.entries.get(key);
    if (entry === undefined) {
      entry = new BatchEntry(this, key, makeBatch);
      this.entries.set(key, entry);
    }
    return entry;
  }

  deleteEntry(key: string): void {
    this.entries.delete(key);
  }

  /** Should be called before each render, after world matrices have been
   * updated. */
  flush(renderer: THREE.WebGLRenderer): void {
    this.entries.forEach((entry) => entry.flush(renderer));
  }
}
