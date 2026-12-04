import { Hud, OrthographicCamera } from "@react-three/drei";
import { ThreeEvent, useFrame, useThree } from "@react-three/fiber";
import React, { useContext, useMemo, useRef, useState } from "react";
import * as THREE from "three";
import { ViewerContext } from "./ViewerContext";
import { ViewHelperMessage } from "./WebsocketMessages";

/** Distance from the center of the view helper to the viewport edges, in
 * pixels. */
const MARGIN_PX = 80;
/** Length of each axis, in pixels. */
const AXIS_LENGTH_PX = 40;

/** Colors match the axes of viser's coordinate frames. */
const AXES = [
  { label: "X", color: "#cc0000", direction: new THREE.Vector3(1, 0, 0) },
  { label: "Y", color: "#00cc00", direction: new THREE.Vector3(0, 1, 0) },
  { label: "Z", color: "#0000cc", direction: new THREE.Vector3(0, 0, 1) },
] as const;

/** Rotations that turn a box along +X into one along each axis. */
const AXIS_ROTATIONS: [number, number, number][] = [
  [0, 0, 0],
  [0, 0, Math.PI / 2],
  [0, -Math.PI / 2, 0],
];

/** Axes gizmo drawn in a corner of the viewport, configured from the server
 * via `ViewHelperMessage`. It shows the world axes as seen from the current
 * camera; clicking an axis head moves the camera onto that axis, looking at
 * the current orbit target from the same distance.
 *
 * It renders through drei's <Hud>, which takes over the render loop (the main
 * scene is drawn first, then the gizmo on top). Unmount it when the canvas is
 * out of view, so that <DisableRender> keeps working. */
export function ViewHelper() {
  const viewer = useContext(ViewerContext)!;
  const config = viewer.useEnvironment((state) => state.viewHelper);
  if (!config.enabled) return null;
  return (
    <Hud renderPriority={1}>
      <OrthographicCamera makeDefault position={[0, 0, 200]} />
      <ViewHelperAxes placement={config.placement} />
    </Hud>
  );
}

function ViewHelperAxes({
  placement,
}: {
  placement: ViewHelperMessage["placement"];
}) {
  const viewer = useContext(ViewerContext)!;
  const size = useThree((state) => state.size);
  const groupRef = useRef<THREE.Group>(null);

  // Orient the axes like the world axes appear from the main camera:
  // R_gizmo = R_camera^-1 * R_threeworld_world.
  const rootQuaternion = useMemo(() => new THREE.Quaternion(), []);
  useFrame(() => {
    const camera = viewer.mutable.current.camera;
    const group = groupRef.current;
    if (camera === null || group === null) return;
    getRootQuaternion(viewer, rootQuaternion);
    group.quaternion.copy(camera.quaternion).invert().multiply(rootQuaternion);
  });

  // Moves the camera onto the clicked axis. This runs on click (pointer up)
  // rather than pointer down: camera-controls also sees the press, and a
  // transition started while it treats the press as a drag does not run.
  const onAxisClick = (
    event: ThreeEvent<MouseEvent>,
    direction: THREE.Vector3,
  ) => {
    event.stopPropagation();
    const controls = viewer.mutable.current.cameraControl;
    if (controls === null) return;
    const target = controls.getTarget(new THREE.Vector3());
    const offset = direction
      .clone()
      .applyQuaternion(getRootQuaternion(viewer, new THREE.Quaternion()))
      .multiplyScalar(controls.distance);
    controls.setLookAt(
      target.x + offset.x,
      target.y + offset.y,
      target.z + offset.z,
      target.x,
      target.y,
      target.z,
      true,
    );
  };

  const x = placement.endsWith("left")
    ? -size.width / 2 + MARGIN_PX
    : size.width / 2 - MARGIN_PX;
  const y = placement.startsWith("top")
    ? size.height / 2 - MARGIN_PX
    : -size.height / 2 + MARGIN_PX;

  return (
    <group position={[x, y, 0]}>
      <group ref={groupRef} scale={AXIS_LENGTH_PX}>
        {AXES.map((axis, i) => (
          <React.Fragment key={axis.label}>
            <group rotation={AXIS_ROTATIONS[i]}>
              <mesh position={[0.4, 0, 0]}>
                <boxGeometry args={[0.8, 0.05, 0.05]} />
                <meshBasicMaterial color={axis.color} toneMapped={false} />
              </mesh>
            </group>
            <AxisHead
              color={axis.color}
              label={axis.label}
              position={axis.direction}
              onClick={(event) => onAxisClick(event, axis.direction)}
            />
            <AxisHead
              color={axis.color}
              label={null}
              position={axis.direction.clone().negate()}
              onClick={(event) =>
                onAxisClick(event, axis.direction.clone().negate())
              }
            />
          </React.Fragment>
        ))}
      </group>
    </group>
  );
}

/** A disc at the end of an axis; labeled for positive axes. */
function AxisHead({
  color,
  label,
  position,
  onClick,
}: {
  color: string;
  label: string | null;
  position: THREE.Vector3;
  onClick: (event: ThreeEvent<MouseEvent>) => void;
}) {
  const [hovered, setHovered] = useState(false);
  const texture = useMemo(() => {
    const canvas = document.createElement("canvas");
    canvas.width = 64;
    canvas.height = 64;
    const context = canvas.getContext("2d")!;
    context.beginPath();
    context.arc(32, 32, 16, 0, 2 * Math.PI);
    context.fillStyle = color;
    context.fill();
    if (label !== null) {
      context.font = "bold 18px Inter, Arial, sans-serif";
      context.textAlign = "center";
      context.fillStyle = "#ffffff";
      context.fillText(label, 32, 39);
    }
    return new THREE.CanvasTexture(canvas);
  }, [color, label]);
  React.useEffect(() => () => texture.dispose(), [texture]);

  return (
    <sprite
      position={position}
      scale={(label === null ? 0.75 : 1.0) * (hovered ? 1.2 : 1.0)}
      onPointerDown={(event) => {
        event.stopPropagation();
        // Capture the pointer like drei's gizmos do, so the canvas does not
        // also treat this press as a scene pointer click.
        (event.target as unknown as Element).setPointerCapture(event.pointerId);
      }}
      onClick={onClick}
      onPointerOver={(event) => {
        event.stopPropagation();
        setHovered(true);
      }}
      onPointerOut={(event) => {
        event.stopPropagation();
        setHovered(false);
      }}
    >
      <spriteMaterial
        map={texture}
        alphaTest={0.3}
        opacity={label === null ? 0.75 : 1.0}
        toneMapped={false}
      />
    </sprite>
  );
}

/** Rotation from viser's world frame to the three.js world frame (the root
 * node's orientation, set by `set_up_direction()`), written into `out`. */
function getRootQuaternion(
  viewer: React.ContextType<typeof ViewerContext>,
  out: THREE.Quaternion,
): THREE.Quaternion {
  const wxyz = viewer!.useSceneTree.get("")?.wxyz ?? [1, 0, 0, 0];
  return out.set(wxyz[1], wxyz[2], wxyz[3], wxyz[0]);
}
