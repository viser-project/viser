import * as THREE from "three";
import { parentNameOf } from "../SceneTreeState";

type NodeRecord = {
  group: THREE.Group | null;
  /** Number of things in this node's subtree that need to be drawn by walking
   * the scene graph. */
  drawables: number;
};

/** Hides the groups of scene nodes if there's nothing to draw in their subtree. This
 * is unrelated to the visibility of the node: three.js would otherwise visit every
 * node, several times per frame. */
export class SceneNodeGraph {
  private readonly records = new Map<string, NodeRecord>();

  private getRecord(name: string): NodeRecord {
    let record = this.records.get(name);
    if (record === undefined) {
      record = { group: null, drawables: 0 };
      this.records.set(name, record);
    }
    return record;
  }

  private deleteIfUnused(name: string, record: NodeRecord): void {
    if (record.group === null && record.drawables === 0)
      this.records.delete(name);
  }

  private count(name: string, delta: number): void {
    const visit = (ancestor: string) => {
      const record = this.getRecord(ancestor);
      record.drawables += delta;
      if (record.group !== null) record.group.visible = record.drawables > 0;
      this.deleteIfUnused(ancestor, record);
    };
    visit(name);
    while (name !== "") {
      name = parentNameOf(name);
      visit(name);
    }
  }

  /** Register the group of a mounted scene node. */
  attachGroup(name: string, group: THREE.Group): void {
    const record = this.getRecord(name);
    record.group = group;
    group.visible = record.drawables > 0;
  }

  detachGroup(name: string, group: THREE.Group): void {
    const record = this.records.get(name);
    // When a node is remounted, the successor may already be attached.
    if (record === undefined || record.group !== group) return;
    record.group = null;
    this.deleteIfUnused(name, record);
  }

  /** Declare something that needs to be drawn under a scene node. Returns a
   * cleanup function. */
  addDrawable(name: string): () => void {
    this.count(name, 1);
    return () => this.count(name, -1);
  }
}
