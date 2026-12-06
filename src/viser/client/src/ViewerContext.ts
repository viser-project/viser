import "@mantine/core/styles.css";
import "@mantine/notifications/styles.css";
import "./App.css";
import "./index.css";

import { CameraControls } from "@react-three/drei";
import * as THREE from "three";
import React from "react";
import { AutoInstancer } from "./scene/AutoInstancer";
import { SceneNodeGraph } from "./scene/SceneNodeGraph";
import { SceneNodeUpdates } from "./scene/SceneNodeUpdates";
import { useSceneTreeState } from "./SceneTreeState";

import { UseGui } from "./ControlPanel/GuiState";
import { useInitialCameraState } from "./InitialCameraState";
import { useEnvironmentState } from "./EnvironmentState";
import { useDevSettingsStore } from "./DevSettingsStore";
import { GetRenderRequestMessage, Message } from "./WebsocketMessages";
import { InteractionController } from "./pointer/interactionController";

export type NodePoseEntry = {
  wxyz: [number, number, number, number];
  position: [number, number, number];
  poseUpdateState: "updated" | "needsUpdate" | "waitForMakeObject";
};

export type NodePoseDataMap = {
  [name: string]: NodePoseEntry | undefined;
};

// Type definitions for all mutable state.
export type ViewerMutable = {
  // Function references.
  sendMessage: (message: Message) => void;
  sendCamera: (() => void) | null;
  resetCameraPose: ((animate: boolean) => void) | null;
  // Synchronously resize the R3F renderer + camera to a given CSS size (and
  // repaint that frame). Set by SceneContextSetter once the renderer exists.
  // Called from the dock's region-width drag so the GL backbuffer tracks the
  // panel edge on the SAME tick instead of trailing R3F's async ResizeObserver.
  // The caller passes the AUTHORITATIVE size it just computed -- reading the
  // canvas's clientWidth here instead would lag, because the new CSS inset isn't
  // reliably reflowed yet at this point in the drag frame. Null until mount.
  syncCanvasSize: ((width: number, height: number) => void) | null;
  // Request a frame. The R3F canvas runs with frameloop="demand": nothing
  // renders unless something asks for it. React-driven changes (props on
  // three objects, store writes such as resize/DPR) invalidate automatically
  // via R3F; anything that mutates the visible scene IMPERATIVELY (message
  // batches, pointer/hover refs, drags, worker callbacks, animations) must
  // call this. Each request also opens a short "settle" window of continuous
  // frames so async follow-ups (texture decodes, sort-worker replies,
  // deferred effects) land without their own request; a 1 Hz heartbeat
  // catches anything missed. See SceneContextSetter in App.tsx.
  requestRender: () => void;
  // Drain the message queue now, outside the render loop. Installed by
  // FrameSynchronizedMessageHandler; null until it mounts. Used by
  // enqueueMessages() (MessageHandler.tsx) for hidden-tab and GUI-only
  // batches.
  drainMessageQueue: (() => void) | null;

  // DOM/Three.js references.
  canvas: HTMLCanvasElement | null;
  canvas2d: HTMLCanvasElement | null;
  scene: THREE.Scene | null;
  camera: THREE.PerspectiveCamera | null;
  backgroundMaterial: THREE.ShaderMaterial | null;
  cameraControl: CameraControls | null;
  /** Server-configured max orbit distance. The camera-controls instance's
   * own `maxDistance` is an EFFECTIVE bound that ratchets up to the current
   * distance whenever the camera is placed beyond this configured value
   * (server-set pose, initial camera): camera-controls clamps every user
   * dolly to [min, max], so a hard bound teleported such cameras to the
   * boundary on the first scroll tick. See the per-frame reconciliation in
   * SynchronizedCameraControls. */
  configuredMaxOrbitDistance: number;

  // Scene management.
  nodeRefFromName: {
    [name: string]: undefined | THREE.Object3D;
  };

  // Message and rendering state.
  messageQueue: Message[];
  // True until the first message batch of the current connection is processed.
  // Reset to true on every (re)connect so the root-orientation-first ordering
  // hack runs again. Lives here (not a component ref) so WebsocketInterface can
  // reset it on reconnect.
  firstMessageBatch: boolean;
  // Render-capture state machine (driven by the two useFrame hooks in
  // MessageHandler.tsx's FrameSynchronizedMessageHandler): "ready" ->
  // nothing pending; "commit_wait" -> request processed alongside other
  // messages, give React one frame to commit them; "capture" -> capture
  // this frame. Message handling is gated on "ready".
  getRenderRequestState: "ready" | "commit_wait" | "capture";
  getRenderRequest: null | GetRenderRequestMessage;

  // Diagnostic snapshot for the initial-camera / scene-orientation flow,
  // exposed via window.__viserMutable for e2e tests + debugging. See
  // initial_pose_and_scene_orientation.md. `rootWxyzAtCapture` is the root
  // node's orientation observed when SynchronizedCameraControls captured
  // `initialT` at mount -- a mount-ordering race would leave this at identity
  // [1,0,0,0] instead of the +Z-up default [0.5,-0.5,0.5,0.5].
  initialCameraDiagnostic: {
    rootWxyzAtCapture: [number, number, number, number];
  } | null;

  // Skinned mesh state, keyed PER VARIANT via variantKey(owner,
  // name): each scope's variant of a name owns independent bone state, so
  // bone updates for a shadowed variant accumulate without corrupting the
  // effective one, and promotion finds the promoted variant's state intact.
  skinnedMeshState: {
    [ownerAndName: string]: {
      initialized: boolean;
      // True once a mounted SkinnedMesh instance has claimed this entry.
      // Entries can be recreated without a remount (FilePlayback's loop and
      // its same-batch remove + re-add replay same message refs into a
      // kept-mounted tree), so the surviving instance must be able to adopt
      // an UNCLAIMED fresh entry -- while never touching one already
      // claimed by a different live instance (same-name re-add race).
      claimed: boolean;
      dirty: boolean; // Flag to track if bones need updating.
      poses: {
        wxyz: [number, number, number, number];
        position: [number, number, number];
      }[];
    };
  };

  // Per-node pose data. Stored outside the reactive store to avoid
  // triggering React re-renders on every pose update.
  nodePoseData: NodePoseDataMap;
};

export { variantKey } from "./SceneTreeState";

export type ViewerContextContents = {
  // Non-mutable state.
  messageSource: "websocket" | "file_playback" | "embed";

  // Store hooks and actions.
  useSceneTree: ReturnType<typeof useSceneTreeState>["store"];
  sceneTreeActions: ReturnType<typeof useSceneTreeState>["actions"];
  /** Queue of nodes with pending updates to their three.js objects. Writes to
   * `useSceneTree` are tracked automatically; anything that modifies a node's
   * entry in `mutable.nodePoseData` needs to mark it dirty. */
  sceneNodeUpdates: SceneNodeUpdates;
  /** Keeps track of which scene nodes have something to draw. */
  sceneNodeGraph: SceneNodeGraph;
  /** Draws large numbers of similar scene nodes. */
  autoInstancer: AutoInstancer;
  useEnvironment: ReturnType<typeof useEnvironmentState>;
  useGui: UseGui["store"];
  useGuiConfig: UseGui["configStore"];
  guiActions: UseGui["actions"];
  useDevSettings: ReturnType<typeof useDevSettingsStore>;
  useInitialCamera: ReturnType<typeof useInitialCameraState>["store"];
  initialCameraActions: ReturnType<typeof useInitialCameraState>["actions"];

  // Single reference to all mutable state.
  mutable: React.MutableRefObject<ViewerMutable>;

  // Per-viewer pointer/hover/camera interaction coordinator.
  interaction: InteractionController;
};

export const ViewerContext = React.createContext<null | ViewerContextContents>(
  null,
);
