import { describe, expect, it } from "vitest";
import * as THREE from "three";
import { SceneNodeGraph } from "./SceneNodeGraph";

describe("SceneNodeGraph", () => {
  function setup(names: string[]) {
    const graph = new SceneNodeGraph();
    const groups: { [name: string]: THREE.Group } = {};
    for (const name of names) {
      groups[name] = new THREE.Group();
      if (name !== "")
        groups[name.slice(0, name.lastIndexOf("/"))].add(groups[name]);
      graph.attachGroup(name, groups[name]);
    }
    return { graph, groups };
  }

  it("hides subtrees without drawables", () => {
    const { graph, groups } = setup(["", "/a", "/a/b", "/c"]);
    expect(groups[""].visible).toBe(false);
    const remove = graph.addDrawable("/a/b");
    const remove2 = graph.addDrawable("/a/b");
    const visible = () =>
      Object.keys(groups).filter((name) => groups[name].visible);
    expect(visible()).toEqual(["", "/a", "/a/b"]);
    remove();
    expect(visible()).toEqual(["", "/a", "/a/b"]);
    remove2();
    expect(visible()).toEqual([]);
  });

  it("works when nodes are counted before they're attached", () => {
    const graph = new SceneNodeGraph();
    graph.addDrawable("/a/b");
    const group = new THREE.Group();
    graph.attachGroup("/a", group);
    expect(group.visible).toBe(true);
  });

  it("doesn't detach successors", () => {
    const graph = new SceneNodeGraph();
    const [first, second] = [new THREE.Group(), new THREE.Group()];
    graph.attachGroup("/a", first);
    graph.attachGroup("/a", second);
    graph.detachGroup("/a", first);
    graph.addDrawable("/a");
    expect(second.visible).toBe(true);
  });

  it("doesn't leak", () => {
    const { graph, groups } = setup(["", "/a", "/a/b"]);
    graph.addDrawable("/a/b")();
    for (const name of Object.keys(groups))
      graph.detachGroup(name, groups[name]);
    // @ts-ignore Private.
    expect(graph.records.size).toBe(0);
  });
});
