/** Gaussian splatting implementation for viser.
 *
 * This borrows heavily from existing open-source implementations. Particularly
 * useful references:
 * - https://github.com/quadjr/aframe-gaussian-splatting
 * - https://github.com/antimatter15/splat
 * - https://github.com/pmndrs/drei
 * - https://github.com/vincent-lecrubier-skydio/react-three-fiber-gaussian-splat
 *
 * Usage should look like:
 *
 * <Canvas>
 *   <SplatRenderContext>
 *     <SplatObject buffer={buffer} />
 *   </SplatRenderContext>
 * </Canvas>
 *
 * Where `buffer` contains serialized Gaussian attributes. SplatObjects are
 * globally sorted by a worker (with some help from WebAssembly + SIMD
 * intrinsics), and then rendered as a single threejs mesh. Unlike other R3F
 * implementations that we're aware of, this enables correct compositing
 * between multiple splat objects.
 */

import MakeSorterModuleFactory from "./WasmSorter/Sorter.mjs";
// Import WASM as base64 URL for inlining - avoids import.meta.url issues with blob URLs.
import SorterWasmUrl from "./WasmSorter/Sorter.wasm?url";

// Fetch WASM binary and pass to Emscripten module to avoid import.meta.url issues.
const SorterModulePromise = fetch(SorterWasmUrl)
  .then((response) => response.arrayBuffer())
  .then((wasmBinary) => MakeSorterModuleFactory({ wasmBinary }));

import React from "react";
import * as THREE from "three";
import SplatSortWorker from "./SplatSortWorker?worker&inline";
import { useFrame, useThree } from "@react-three/fiber";
import { SorterWorkerIncoming } from "./SplatSortWorker";
import { v4 as uuidv4 } from "uuid";

import {
  GaussianSplatsContext,
  createGaussianMeshProps,
  useGaussianSplatStore,
  type GaussianMeshProps,
} from "./GaussianSplatsHelpers";
import { ViewerContext } from "../ViewerContext";
import { SPLAT_RENDER_ORDER } from "../renderOrders";

/**Provider for creating splat rendering context.*/
export function SplatRenderContext({
  children,
}: {
  children: React.ReactNode;
}) {
  const splatState = useGaussianSplatStore();
  return (
    <GaussianSplatsContext.Provider
      value={{
        gaussianSplatState: splatState,
        updateCamera: React.useRef(null),
        meshPropsRef: React.useRef(null),
      }}
    >
      <SplatRenderer />
      {children}
    </GaussianSplatsContext.Provider>
  );
}
export const SplatObject = React.forwardRef<
  THREE.Group,
  {
    buffer: Uint32Array;
    sceneNodeName?: string;
    children?: React.ReactNode;
  }
>(function SplatObject({ buffer, sceneNodeName, children }, ref) {
  const splatContext = React.useContext(GaussianSplatsContext)!;
  const { setBuffer, removeBuffer } = splatContext.gaussianSplatState.actions;
  const nodeRefFromId = splatContext.gaussianSplatState.store(
    (state) => state.nodeRefFromId,
  );
  const sceneNodeNameFromId = splatContext.gaussianSplatState.store(
    (state) => state.sceneNodeNameFromId,
  );
  // Use stable ID per component instance (not dependent on buffer).
  const name = React.useMemo(() => uuidv4(), []);

  // Cleanup only on unmount.
  React.useEffect(() => {
    return () => {
      removeBuffer(name);
      delete nodeRefFromId.current[name];
      delete sceneNodeNameFromId.current[name];
    };
  }, [name, removeBuffer, nodeRefFromId, sceneNodeNameFromId]);

  // Update buffer when it changes.
  React.useEffect(() => {
    setBuffer(name, buffer);
  }, [name, buffer, setBuffer]);

  return (
    <group
      ref={(obj) => {
        // We'll (a) forward the ref and (b) store it in the splat rendering
        // state. The latter is used to update the sorter and shader.
        if (obj === null) return;
        if (ref !== null) {
          if ("current" in ref) {
            ref.current = obj;
          } else {
            ref(obj);
          }
        }
        nodeRefFromId.current[name] = obj;
        if (sceneNodeName !== undefined) {
          sceneNodeNameFromId.current[name] = sceneNodeName;
        }
      }}
    >
      {children}
    </group>
  );
});

/** External interface. Component should be added to the root of canvas.  */
function SplatRenderer() {
  const splatContext = React.useContext(GaussianSplatsContext)!;
  const groupBufferFromId = splatContext.gaussianSplatState.store(
    (state) => state.groupBufferFromId,
  );

  // Only mount implementation (which will load sort worker, etc) if there are
  // Gaussians to render.
  return Object.keys(groupBufferFromId).length > 0 ? (
    <SplatRendererImpl />
  ) : null;
}

function SplatRendererImpl() {
  const splatContext = React.useContext(GaussianSplatsContext)!;
  const viewer = React.useContext(ViewerContext)!;
  const groupBufferFromId = splatContext.gaussianSplatState.store(
    (state) => state.groupBufferFromId,
  );
  const nodeRefFromId = splatContext.gaussianSplatState.store(
    (state) => state.nodeRefFromId,
  );
  const sceneNodeNameFromId = splatContext.gaussianSplatState.store(
    (state) => state.sceneNodeNameFromId,
  );
  const { maxTextureSize, reversedDepthBuffer } = useThree(
    (state) => state.gl,
  ).capabilities;

  // Refs to persist resources across re-renders.
  const sortWorkerRef = React.useRef<Worker | null>(null);
  const meshPropsRef = React.useRef<GaussianMeshProps | null>(null);
  const prevMergedRef = React.useRef<{
    gaussianBuffer: Uint32Array;
    numGaussians: number;
    numGroups: number;
    groupIndices: Uint32Array;
  } | null>(null);
  const isFirstRenderRef = React.useRef(true);
  // Raw (pre-mask) transform baseline for per-frame change detection.
  // Declared HERE, above the buffer-update block, so a size-changing update
  // can invalidate it directly (length 0 never matches, forcing the next
  // frame to re-write, re-mask hidden groups to 1e10, and re-upload -- the
  // fresh transform texture starts unmasked).
  const prevRowMajorT_camera_groupsRef = React.useRef<Float32Array>(
    new Float32Array(0),
  );
  const initializedBufferTextureRef = React.useRef(false);

  // Force component to re-render when mesh props change.
  const [, forceUpdate] = React.useReducer((x) => x + 1, 0);

  // Consolidate Gaussian groups into a single buffer.
  // Memoized on groupBufferFromId reference -- the store returns the same
  // reference when state hasn't changed, so this avoids re-merging every render.
  const merged = React.useMemo(
    () => mergeGaussianGroups(groupBufferFromId),
    [groupBufferFromId],
  );

  // Helper function to post messages to worker.
  const postToWorker = React.useCallback((message: SorterWorkerIncoming) => {
    if (sortWorkerRef.current) {
      sortWorkerRef.current.postMessage(message);
    }
  }, []);

  // Check if buffer content has changed (reference equality, since merged is memoized).
  const bufferChanged =
    !prevMergedRef.current ||
    merged.gaussianBuffer !== prevMergedRef.current.gaussianBuffer;

  // Check if number of Gaussians or groups changed (requires texture resize).
  const sizeChanged =
    prevMergedRef.current &&
    (merged.numGaussians !== prevMergedRef.current.numGaussians ||
      merged.numGroups !== prevMergedRef.current.numGroups);

  // Initialize resources on first render.
  if (isFirstRenderRef.current) {
    // Create mesh props.
    meshPropsRef.current = createGaussianMeshProps(
      merged.gaussianBuffer,
      merged.numGroups,
      maxTextureSize,
    );

    // Show splats immediately with identity sort order. This makes splats
    // visible before the WASM sorter finishes compiling + first sort, at the
    // cost of incorrect back-to-front ordering until the sort completes.
    const numGaussians = meshPropsRef.current.numGaussians;
    const identityIndices = meshPropsRef.current.sortedIndexAttribute
      .array as Uint32Array;
    for (let i = 0; i < numGaussians; i++) {
      identityIndices[i] = i;
    }
    meshPropsRef.current.sortedIndexAttribute.needsUpdate = true;
    meshPropsRef.current.material.uniforms.numGaussians.value = numGaussians;
    meshPropsRef.current.textureBuffer.needsUpdate = true;
    initializedBufferTextureRef.current = true;

    // Create sorting worker.
    sortWorkerRef.current = new SplatSortWorker();
    sortWorkerRef.current.onmessage = (e) => {
      const sortedIndices = e.data.sortedIndices as Uint32Array;
      if (meshPropsRef.current) {
        // Handle case where sorted indices might be from a previous buffer size.
        if (sortedIndices.length === meshPropsRef.current.numGaussians) {
          meshPropsRef.current.sortedIndexAttribute.set(sortedIndices);
          meshPropsRef.current.sortedIndexAttribute.needsUpdate = true;
          viewer.mutable.current.requestRender();
        }
      }
    };

    // Send initial buffer to worker.
    postToWorker({
      setBuffer: merged.gaussianBuffer,
      setGroupIndices: merged.groupIndices,
    });

    prevMergedRef.current = merged;
    isFirstRenderRef.current = false;
  } else if (bufferChanged && meshPropsRef.current) {
    // Handle buffer updates.
    if (sizeChanged) {
      // Size changed - need to recreate mesh props.
      const oldProps = meshPropsRef.current;

      // Create new mesh props with new size.
      meshPropsRef.current = createGaussianMeshProps(
        merged.gaussianBuffer,
        merged.numGroups,
        maxTextureSize,
      );

      // Dispose old resources.
      oldProps.textureBuffer.dispose();
      oldProps.geometry.dispose();
      oldProps.material.dispose();
      oldProps.textureT_camera_groups.dispose();

      // The fresh transform texture starts UNMASKED: invalidate the raw
      // change-detection baseline so the next frame re-writes, re-masks
      // (hidden groups to 1e10), and re-uploads. With an unchanged group
      // count and a stationary camera, a stale baseline matched the raw
      // transforms exactly -- nothing fired, and hidden splat groups became
      // visible after the buffer update.
      prevRowMajorT_camera_groupsRef.current = new Float32Array(0);

      // Update worker with new buffer. numGroups lets the worker detect a
      // group-count change and drop a now-wrong-sized transform array
      // before it sorts against it (OOB).
      postToWorker({
        updateBuffer: merged.gaussianBuffer,
        updateGroupIndices: merged.groupIndices,
        updateNumGroups: merged.numGroups,
      });

      // Skip fade-in animation on updates, set numGaussians immediately.
      meshPropsRef.current.material.uniforms.transitionInState.value = 1.0;
      meshPropsRef.current.material.uniforms.numGaussians.value =
        merged.numGaussians;
      meshPropsRef.current.textureBuffer.needsUpdate = true;

      // Force re-render to update the mesh component.
      forceUpdate();
    } else {
      // Same size - update texture data in place.
      const textureData = meshPropsRef.current.textureBuffer.image
        .data as Uint32Array;
      textureData.fill(0);
      textureData.set(merged.gaussianBuffer);
      meshPropsRef.current.textureBuffer.needsUpdate = true;

      // Update worker with new buffer. numGroups lets the worker detect a
      // group-count change and drop a now-wrong-sized transform array
      // before it sorts against it (OOB).
      postToWorker({
        updateBuffer: merged.gaussianBuffer,
        updateGroupIndices: merged.groupIndices,
        updateNumGroups: merged.numGroups,
      });

      // Skip fade-in animation on updates.
      meshPropsRef.current.material.uniforms.transitionInState.value = 1.0;
    }

    prevMergedRef.current = merged;
  }

  // Keep context meshPropsRef in sync.
  splatContext.meshPropsRef.current = meshPropsRef.current;

  // Cleanup on unmount only.
  React.useEffect(() => {
    return () => {
      if (meshPropsRef.current) {
        meshPropsRef.current.textureBuffer.dispose();
        meshPropsRef.current.geometry.dispose();
        meshPropsRef.current.material.dispose();
        meshPropsRef.current.textureT_camera_groups.dispose();
      }
      if (sortWorkerRef.current) {
        sortWorkerRef.current.postMessage({ close: true });
      }
      // Free the main-thread WASM Sorter (embind object; not GC'd).
      sorterDisposedRef.current = true;
      if (SorterRef.current) {
        SorterRef.current.delete();
        SorterRef.current = null;
      }
    };
  }, []);

  // Per-frame updates. This is in charge of synchronizing transforms and
  // triggering sorting.
  //
  // We pre-allocate matrices to make life easier for the garbage collector.
  const meshRef = React.useRef<THREE.Mesh>(null);
  const tmpT_camera_group = React.useMemo(() => new THREE.Matrix4(), []);
  const Tz_camera_groupsRef = React.useRef<Float32Array>(
    new Float32Array(merged.numGroups * 4),
  );
  const prevVisiblesRef = React.useRef<boolean[]>([]);

  // Update Tz_camera_groups size if numGroups changed.
  if (Tz_camera_groupsRef.current.length !== merged.numGroups * 4) {
    Tz_camera_groupsRef.current = new Float32Array(merged.numGroups * 4);
  }

  // Track previous camera parameters to avoid redundant updates.
  const prevCameraParams = React.useRef({
    fovY: 0,
    aspect: 0,
    near: 0,
    far: 0,
  });

  // Store projection matrix for 1-frame delay to match texture upload timing.
  const pendingProjectionMatrix = React.useRef(
    new THREE.Matrix4().makePerspective(-1, 1, 1, -1, 0.1, 1000),
  );

  // Make local sorter for blocking sorts (e.g., rendering from virtual cameras).
  // `SorterRef` is an Emscripten embind object that owns WASM-heap allocations;
  // it is only released by an explicit `.delete()` (GC does not reclaim it), so
  // it must be deleted on unmount. `sorterDisposedRef` guards the async
  // creation below from instantiating a Sorter after the component unmounts.
  const SorterRef = React.useRef<any>(null);
  const sorterDisposedRef = React.useRef(false);
  const sorterBufferVersionRef = React.useRef<number>(0);
  const currentBufferVersionRef = React.useRef<number>(0);

  // Update buffer version when buffer changes.
  if (bufferChanged) {
    currentBufferVersionRef.current += 1;
  }

  // Update local sorter when buffer changes.
  React.useEffect(() => {
    if (sorterBufferVersionRef.current !== currentBufferVersionRef.current) {
      sorterBufferVersionRef.current = currentBufferVersionRef.current;
      (async () => {
        if (SorterRef.current) {
          SorterRef.current.setBuffer(
            merged.gaussianBuffer,
            merged.groupIndices,
          );
          return;
        }
        // Await the module BEFORE constructing, so bailing out below never
        // orphans a live Sorter (embind objects are only freed by an explicit
        // .delete(); GC does not reclaim their WASM-heap allocations).
        const module = await SorterModulePromise;
        // The component may have unmounted while the module was loading.
        if (sorterDisposedRef.current) return;
        if (SorterRef.current) {
          // Multiple buffer updates raced past the await; an earlier
          // continuation already constructed the Sorter. Same-promise
          // continuations resume in registration order, so we're the newer
          // buffer version: push our data into the live instance instead of
          // constructing (and leaking) a second one.
          SorterRef.current.setBuffer(
            merged.gaussianBuffer,
            merged.groupIndices,
          );
          return;
        }
        SorterRef.current = new module.Sorter(
          merged.gaussianBuffer,
          merged.groupIndices,
        );
      })();
    }
  }, [merged.gaussianBuffer, merged.groupIndices]);

  const updateCamera = React.useCallback(
    function updateCamera(
      camera: THREE.PerspectiveCamera,
      width: number,
      height: number,
      blockingSort: boolean,
    ) {
      const meshProps = meshPropsRef.current;
      if (meshProps === null) return;

      // Force immediate camera matrix updates to avoid lag.
      camera.updateMatrixWorld(true);
      camera.updateProjectionMatrix();

      // Update camera parameter uniforms.
      const fovY = ((camera as THREE.PerspectiveCamera).fov * Math.PI) / 180.0;
      const aspect = width / height;

      if (meshProps.material === undefined) return;

      const uniforms = meshProps.material.uniforms;
      uniforms.near.value = camera.near;
      uniforms.far.value = camera.far;
      uniforms.viewport.value = [width, height];

      const Tz_camera_groups = Tz_camera_groupsRef.current;
      const prevVisibles = prevVisiblesRef.current;

      // Ensure prevRowMajorT_camera_groups has correct size.
      if (
        prevRowMajorT_camera_groupsRef.current.length !==
        meshProps.rowMajorT_camera_groups.length
      ) {
        prevRowMajorT_camera_groupsRef.current =
          meshProps.rowMajorT_camera_groups.slice().fill(0);
      }
      const prevRowMajorT_camera_groups =
        prevRowMajorT_camera_groupsRef.current;

      // Update group transforms.
      const T_camera_world = camera.matrixWorldInverse;
      const groupVisibles: boolean[] = [];
      let visibilitiesChanged = false;
      for (const [groupIndex, name] of Object.keys(
        groupBufferFromId,
      ).entries()) {
        const node = nodeRefFromId.current[name];
        if (node === undefined) continue;
        tmpT_camera_group.copy(T_camera_world).multiply(node.matrixWorld);
        const colMajorElements = tmpT_camera_group.elements;
        Tz_camera_groups.set(
          [
            colMajorElements[2],
            colMajorElements[6],
            colMajorElements[10],
            colMajorElements[14],
          ],
          groupIndex * 4,
        );
        const rowMajorElements = tmpT_camera_group.transpose().elements;
        meshProps.rowMajorT_camera_groups.set(
          rowMajorElements.slice(0, 12),
          groupIndex * 12,
        );

        // Determine visibility from the scene tree's precomputed
        // effectiveVisibility, which accounts for the full parent chain.
        const sceneNodeName = sceneNodeNameFromId.current[name];
        const sceneNode = sceneNodeName
          ? viewer.useSceneTree.get(sceneNodeName)
          : undefined;
        const visibleNow =
          node.parent !== null && (sceneNode?.effectiveVisibility ?? true);
        groupVisibles.push(visibleNow);
        if (prevVisibles[groupIndex] !== visibleNow) {
          prevVisibles[groupIndex] = visibleNow;
          visibilitiesChanged = true;
        }
      }

      const groupsMovedWrtCam = !meshProps.rowMajorT_camera_groups.every(
        (v, i) => v === prevRowMajorT_camera_groups[i],
      );
      // Snapshot the RAW transforms as the change-detection baseline BEFORE
      // the visibility mask below overwrites hidden groups with 1e10:
      // saving the MASKED array made the freshly-written real transform
      // differ from prev on every frame while any group was hidden -- a
      // full O(N) re-sort plus a GPU texture upload at refresh rate with a
      // stationary camera.
      if (groupsMovedWrtCam)
        prevRowMajorT_camera_groups.set(meshProps.rowMajorT_camera_groups);

      if (groupsMovedWrtCam) {
        // Gaussians need to be re-sorted.
        if (blockingSort && SorterRef.current !== null) {
          const sortedIndices = SorterRef.current.sort(
            Tz_camera_groups,
          ) as Uint32Array;
          meshProps.sortedIndexAttribute.set(sortedIndices);
          meshProps.sortedIndexAttribute.needsUpdate = true;
        } else {
          postToWorker({
            setTz_camera_groups: Tz_camera_groups,
          });
        }
      }
      if (groupsMovedWrtCam || visibilitiesChanged) {
        // If a group is not visible, throw it off the screen.
        for (const [i, visible] of groupVisibles.entries()) {
          if (!visible) {
            meshProps.rowMajorT_camera_groups[i * 12 + 3] = 1e10;
            meshProps.rowMajorT_camera_groups[i * 12 + 7] = 1e10;
            meshProps.rowMajorT_camera_groups[i * 12 + 11] = 1e10;
          }
        }
        meshProps.textureT_camera_groups.needsUpdate = true;
      }

      const near = camera.near;
      const far = camera.far;

      if (blockingSort) {
        // get_render() draws this camera exactly once, so its projection can't
        // be delayed, and must stay out of the interactive camera's pending
        // state. `camera.reversedDepth` isn't set until a camera's first render.
        const top = near * Math.tan(fovY / 2);
        const right = top * aspect;
        uniforms.projectionMatrixCustom.value.makePerspective(
          -right,
          right,
          top,
          -top,
          near,
          far,
          THREE.WebGLCoordinateSystem,
          reversedDepthBuffer,
        );
        return;
      }

      // Apply the previous frame's projection matrix (1-frame delay for sync with texture).
      meshProps.material.uniforms.projectionMatrixCustom.value.copy(
        pendingProjectionMatrix.current,
      );

      // Calculate projection matrix for next frame (only if parameters changed).
      const params = prevCameraParams.current;

      if (
        fovY !== params.fovY ||
        aspect !== params.aspect ||
        near !== params.near ||
        far !== params.far
      ) {
        const tanHalfFovY = Math.tan(fovY / 2);
        const top = near * tanHalfFovY;
        const bottom = -top;
        const right = top * aspect;
        const left = -right;

        pendingProjectionMatrix.current.makePerspective(
          left,
          right,
          top,
          bottom,
          near,
          far,
          THREE.WebGLCoordinateSystem,
          camera.reversedDepth,
        );

        params.fovY = fovY;
        params.aspect = aspect;
        params.near = near;
        params.far = far;
      }
    },
    [
      groupBufferFromId,
      nodeRefFromId,
      sceneNodeNameFromId,
      viewer,
      tmpT_camera_group,
      postToWorker,
      reversedDepthBuffer,
    ],
  );
  splatContext.updateCamera.current = updateCamera;

  useFrame((state, delta) => {
    const mesh = meshRef.current;
    const meshProps = meshPropsRef.current;
    if (
      mesh === null ||
      meshProps === null ||
      sortWorkerRef.current === null ||
      meshProps.rowMajorT_camera_groups.length === 0
    )
      return;

    const uniforms = meshProps.material.uniforms;
    uniforms.transitionInState.value = Math.min(
      uniforms.transitionInState.value + delta * 2.0,
      1.0,
    );
    if (uniforms.transitionInState.value < 1.0)
      viewer.mutable.current.requestRender();

    updateCamera(
      state.camera as THREE.PerspectiveCamera,
      state.viewport.dpr * state.size.width,
      state.viewport.dpr * state.size.height,
      false /* blockingSort */,
    );
  }, -100 /* This should be called early to reduce group transform artifacts. */);

  const meshProps = meshPropsRef.current!;
  return (
    <mesh
      ref={meshRef}
      geometry={meshProps.geometry}
      material={meshProps.material}
      renderOrder={SPLAT_RENDER_ORDER}
    />
  );
}

/**Consolidate groups of Gaussians into a single buffer, to make it possible
 * for them to be sorted globally.*/
function mergeGaussianGroups(groupBufferFromName: {
  [name: string]: Uint32Array;
}) {
  // Create geometry. Each Gaussian will be rendered as a quad.
  let totalBufferLength = 0;
  for (const buffer of Object.values(groupBufferFromName)) {
    totalBufferLength += buffer.length;
  }
  const numGaussians = totalBufferLength / 8;
  const gaussianBuffer = new Uint32Array(totalBufferLength);
  const groupIndices = new Uint32Array(numGaussians);

  let offset = 0;
  for (const [groupIndex, groupBuffer] of Object.values(
    groupBufferFromName,
  ).entries()) {
    groupIndices.fill(
      groupIndex,
      offset / 8,
      (offset + groupBuffer.length) / 8,
    );
    gaussianBuffer.set(groupBuffer, offset);

    // Each Gaussian is allocated
    // - 12 bytes for center x, y, z (float32)
    // - 4 bytes for group index (uint32); we're filling this in now
    //
    // - 12 bytes for covariance (6 terms, float16)
    // - 4 bytes for RGBA (uint8)
    for (let i = 0; i < groupBuffer.length; i += 8) {
      gaussianBuffer[offset + i + 3] = groupIndex;
    }
    offset += groupBuffer.length;
  }

  const numGroups = Object.keys(groupBufferFromName).length;
  return { numGaussians, gaussianBuffer, numGroups, groupIndices };
}
