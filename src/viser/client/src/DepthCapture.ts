import * as THREE from "three";
import { FullScreenQuad } from "three/examples/jsm/postprocessing/Pass.js";

/** Reusable targets for get_render(include_depth=True). */
export class DepthCapture {
  private readonly sceneTarget = new THREE.WebGLRenderTarget(1, 1, {
    depthTexture: new THREE.DepthTexture(1, 1, THREE.FloatType),
  });
  private readonly packedTarget = new THREE.WebGLRenderTarget(1, 1, {
    depthBuffer: false,
  });
  private readonly material = new THREE.ShaderMaterial({
    uniforms: {
      depthMap: { value: this.sceneTarget.depthTexture },
      cameraNear: { value: 0 },
      cameraFar: { value: 0 },
    },
    depthTest: false,
    depthWrite: false,
    blending: THREE.NoBlending,
    toneMapped: false,
    vertexShader: /* glsl */ `
      void main() {
        gl_Position = vec4(position.xy, 0.0, 1.0);
      }
    `,
    fragmentShader: /* glsl */ `
      #include <packing>
      uniform highp sampler2D depthMap;
      uniform float cameraNear;
      uniform float cameraFar;

      void main() {
        // WebGL reads rows bottom-up. Return the same row order as the image.
        ivec2 p = ivec2(gl_FragCoord.xy);
        p.y = textureSize(depthMap, 0).y - 1 - p.y;
        float d = texelFetch(depthMap, p, 0).r;
        #ifdef USE_REVERSED_DEPTH_BUFFER
          const float clearDepth = 0.0;
        #else
          const float clearDepth = 1.0;
        #endif
        float z = d == clearDepth ? 0.0 : -perspectiveDepthToViewZ(d, cameraNear, cameraFar);

        // RGBA8 readback works without floating-point color buffer extensions.
        // Send the float's bytes directly, least significant first.
        uint bits = floatBitsToUint(z);
        uvec4 bytes = (uvec4(bits) >> uvec4(0, 8, 16, 24)) & 255u;
        gl_FragColor = vec4(bytes) / 255.0;
      }
    `,
  });
  private readonly quad = new FullScreenQuad(this.material);

  capture(
    gl: THREE.WebGLRenderer,
    scene: THREE.Scene,
    camera: THREE.PerspectiveCamera,
    width: number,
    height: number,
  ) {
    const previous = gl.getRenderTarget();
    try {
      // The canvas depth buffer isn't readable. Draw the same scene with its
      // original materials so vertex deformation and fragment discards apply.
      this.sceneTarget.setSize(width, height);
      gl.setRenderTarget(this.sceneTarget);
      gl.render(scene, camera);

      this.material.uniforms.cameraNear.value = camera.near;
      this.material.uniforms.cameraFar.value = camera.far;
      this.packedTarget.setSize(width, height);
      gl.setRenderTarget(this.packedTarget);
      this.quad.render(gl);

      const bytes = new Uint8Array(width * height * 4);
      // The read is queued now. Waiting for the GPU must not block the viewer
      // or keep this target bound while the next frame renders.
      return gl
        .readRenderTargetPixelsAsync(
          this.packedTarget,
          0,
          0,
          width,
          height,
          bytes,
        )
        .then(() => bytes);
    } finally {
      gl.setRenderTarget(previous);
    }
  }

  dispose() {
    this.sceneTarget.dispose();
    this.packedTarget.dispose();
    this.material.dispose();
    this.quad.dispose();
  }
}
