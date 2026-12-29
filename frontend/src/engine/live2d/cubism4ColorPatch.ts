/**
 * Runtime compatibility patch for pixi-live2d-display 0.4.0.
 *
 * Cubism 4.2/5 models may use per-drawable MultiplyColor / ScreenColor. The
 * upstream 0.4.0 Cubism4 renderer ignores those colors, which makes
 * screen-colored art meshes (for example the nose shadow) render as raw black
 * texture pixels. This module injects the two uniforms into the existing
 * Cubism4 fragment shaders and binds each drawable's colors in `drawMesh`.
 *
 * The patch is applied to the exported runtime classes, so it survives
 * `npm ci` and Docker rebuilds without editing node_modules.
 */

import * as cubism4Runtime from "pixi-live2d-display/cubism4";

interface CubismRawDrawables {
  multiplyColors?: ArrayLike<number>;
  screenColors?: ArrayLike<number>;
}

interface CubismRawModel {
  drawables?: CubismRawDrawables;
}

interface CubismModelLike {
  _model?: CubismRawModel;
  getDrawableCount(): number;
  getDrawableRenderOrders(): number[];
  getDrawableDynamicFlagIsVisible(drawableIndex: number): boolean;
  getDrawableTextureIndices(drawableIndex: number): number;
  getDrawableVertexIndexCount(drawableIndex: number): number;
  getDrawableVertexCount(drawableIndex: number): number;
  getDrawableVertexIndices(drawableIndex: number): Uint16Array;
  getDrawableVertices(drawableIndex: number): Float32Array;
  getDrawableVertexUvs(drawableIndex: number): Float32Array;
  getDrawableOpacity(drawableIndex: number): number;
  getDrawableBlendMode(drawableIndex: number): number;
  getDrawableInvertedMaskBit(drawableIndex: number): boolean;
  getDrawableCulling(drawableIndex: number): boolean;
}

interface CubismClippingManagerLike {
  setupClippingContext(
    model: CubismModelLike,
    renderer: CubismRendererWebGLPrototype,
  ): void;
  getClippingContextListForDraw(): unknown[];
}

interface CubismShaderSet {
  shaderProgram: WebGLProgram | number;
  uniformMultiplyColorLocation?: WebGLUniformLocation | null;
  uniformScreenColorLocation?: WebGLUniformLocation | null;
}

interface CubismBufferData {
  vertex: WebGLBuffer | null;
  uv: WebGLBuffer | null;
  index: WebGLBuffer | null;
}

interface CubismRendererWebGLPrototype {
  _sortedDrawableIndexList: number[];
  _clippingManager?: CubismClippingManagerLike | null;
  _colorPatchDrawableIndex?: number;
  preDraw(this: CubismRendererWebGLPrototype): void;
  getModel(
    this: CubismRendererWebGLPrototype,
  ): CubismModelLike;
  setClippingContextBufferForDraw(
    this: CubismRendererWebGLPrototype,
    context: unknown,
  ): void;
  setIsCulling(
    this: CubismRendererWebGLPrototype,
    culling: boolean,
  ): void;
  drawMesh(
    this: CubismRendererWebGLPrototype,
    textureNo: number,
    indexCount: number,
    vertexCount: number,
    indexArray: Uint16Array,
    vertexArray: Float32Array,
    uvArray: Float32Array,
    opacity: number,
    colorBlendMode: number,
    invertedMask: boolean,
  ): void;
  doDrawModel(this: CubismRendererWebGLPrototype): void;
}

interface CubismShaderWebGLPrototype {
  gl: WebGLRenderingContext;
  _shaderSets: CubismShaderSet[];
  loadShaderProgram(
    this: CubismShaderWebGLPrototype,
    vertexShaderSource: string,
    fragmentShaderSource: string,
  ): WebGLProgram | number;
  generateShaders(
    this: CubismShaderWebGLPrototype,
  ): void;
  setupShaderProgram(
    this: CubismShaderWebGLPrototype,
    renderer: CubismRendererWebGLPrototype,
    textureId: WebGLTexture | null,
    vertexCount: number,
    vertexArray: Float32Array,
    indexArray: Uint16Array,
    uvArray: Float32Array,
    bufferData: CubismBufferData,
    opacity: number,
    colorBlendMode: number,
    baseColor: unknown,
    isPremultipliedAlpha: boolean,
    matrix4x4: unknown,
    invertedMask: boolean,
  ): void;
}

interface Cubism4RuntimeExtras {
  readonly CubismRenderer_WebGL: {
    prototype: CubismRendererWebGLPrototype;
  };
  readonly CubismShader_WebGL: {
    prototype: CubismShaderWebGLPrototype;
  };
  readonly fragmentShaderSrcPremultipliedAlpha: string;
  readonly fragmentShaderSrcMaskPremultipliedAlpha: string;
  readonly fragmentShaderSrcMaskInvertedPremultipliedAlpha: string;
}

const DEFAULT_MULTIPLY: readonly [number, number, number, number] = [
  1,
  1,
  1,
  1,
];

const DEFAULT_SCREEN: readonly [number, number, number, number] = [
  0,
  0,
  0,
  1,
];

let installed = false;

function readColor(
  source: ArrayLike<number> | undefined,
  drawableIndex: number,
  fallback: readonly [number, number, number, number],
): [number, number, number, number] {
  const offset = drawableIndex * 4;
  if (
    source === undefined ||
    source.length < offset + 4
  ) {
    return [
      fallback[0],
      fallback[1],
      fallback[2],
      fallback[3],
    ];
  }
  return [
    source[offset],
    source[offset + 1],
    source[offset + 2],
    source[offset + 3],
  ];
}

/**
 * Insert the Cubism 4.2 color uniforms and the official premultiplied-alpha
 * color blend before `main()`, then wrap every `s_texture0` sample.
 */
function addColorUniforms(source: string): string {
  const declarations =
    "uniform vec4 u_multiplyColor;" +
    "uniform vec4 u_screenColor;" +
    "vec4 cubismApplyColor(vec4 texColor){" +
    "texColor.rgb=texColor.rgb*u_multiplyColor.rgb;" +
    "texColor.rgb=(texColor.rgb+u_screenColor.rgb*texColor.a)" +
    "-(texColor.rgb*u_screenColor.rgb);" +
    "return texColor;" +
    "}";
  let result = source.replace(
    "void main()",
    `${declarations}void main()`,
  );
  result = result.replace(
    /texture2D\s*\(\s*s_texture0\s*,\s*v_texCoord\s*\)/g,
    "cubismApplyColor(texture2D(s_texture0, v_texCoord))",
  );
  return result;
}

export function ensureCubism4ColorPatch(): void {
  if (installed) {
    return;
  }

  const runtime =
    cubism4Runtime as unknown as typeof cubism4Runtime &
      Cubism4RuntimeExtras;

  if (
    typeof runtime.CubismRenderer_WebGL === "undefined" ||
    typeof runtime.CubismShader_WebGL === "undefined"
  ) {
    throw new Error(
      "pixi-live2d-display 0.4.0 Cubism4 color patch: " +
        "CubismRenderer_WebGL / CubismShader_WebGL are not exported.",
    );
  }

  const rendererProto =
    runtime.CubismRenderer_WebGL.prototype;
  const shaderProto =
    runtime.CubismShader_WebGL.prototype;

  if (
    typeof rendererProto.doDrawModel !== "function" ||
    typeof shaderProto.loadShaderProgram !== "function" ||
    typeof shaderProto.generateShaders !== "function" ||
    typeof shaderProto.setupShaderProgram !== "function"
  ) {
    throw new Error(
      "pixi-live2d-display 0.4.0 Cubism4 color patch: " +
        "renderer/shader methods changed; refusing to patch silently.",
    );
  }

  const colorFragmentSources = new Set<string>([
    runtime.fragmentShaderSrcPremultipliedAlpha,
    runtime.fragmentShaderSrcMaskPremultipliedAlpha,
    runtime.fragmentShaderSrcMaskInvertedPremultipliedAlpha,
  ]);

  for (const source of colorFragmentSources) {
    if (
      typeof source !== "string" ||
      !source.includes("u_baseColor") ||
      !source.includes("void main()")
    ) {
      throw new Error(
        "pixi-live2d-display 0.4.0 Cubism4 color patch: " +
          "Cubism4 fragment shader source anchors are missing.",
      );
    }
  }

  // 1. Compile color variants with the two extra uniforms.
  const originalLoadShaderProgram =
    shaderProto.loadShaderProgram;
  shaderProto.loadShaderProgram = function (
    this: CubismShaderWebGLPrototype,
    vertexShaderSource: string,
    fragmentShaderSource: string,
  ): WebGLProgram | number {
    const fragment = colorFragmentSources.has(
      fragmentShaderSource,
    )
      ? addColorUniforms(fragmentShaderSource)
      : fragmentShaderSource;
    return originalLoadShaderProgram.call(
      this,
      vertexShaderSource,
      fragment,
    );
  };

  // 2. After the original shader generation, cache the new uniform locations.
  const originalGenerateShaders = shaderProto.generateShaders;
  shaderProto.generateShaders = function (
    this: CubismShaderWebGLPrototype,
  ): void {
    originalGenerateShaders.call(this);
    const gl = this.gl;
    for (let index = 1; index < this._shaderSets.length; index += 1) {
      const shaderSet = this._shaderSets[index];
      const program = shaderSet.shaderProgram;
      if (typeof program !== "object" || program === null) {
        continue;
      }
      shaderSet.uniformMultiplyColorLocation =
        gl.getUniformLocation(program, "u_multiplyColor");
      shaderSet.uniformScreenColorLocation =
        gl.getUniformLocation(program, "u_screenColor");
    }
  };

  // 3. Bind the current drawable's colors right before drawElements().
  const originalSetupShaderProgram =
    shaderProto.setupShaderProgram;
  shaderProto.setupShaderProgram = function (
    this: CubismShaderWebGLPrototype,
    renderer: CubismRendererWebGLPrototype,
    textureId: WebGLTexture | null,
    vertexCount: number,
    vertexArray: Float32Array,
    indexArray: Uint16Array,
    uvArray: Float32Array,
    bufferData: CubismBufferData,
    opacity: number,
    colorBlendMode: number,
    baseColor: unknown,
    isPremultipliedAlpha: boolean,
    matrix4x4: unknown,
    invertedMask: boolean,
  ): void {
    originalSetupShaderProgram.call(
      this,
      renderer,
      textureId,
      vertexCount,
      vertexArray,
      indexArray,
      uvArray,
      bufferData,
      opacity,
      colorBlendMode,
      baseColor,
      isPremultipliedAlpha,
      matrix4x4,
      invertedMask,
    );

    const drawableIndex = renderer._colorPatchDrawableIndex;
    if (
      typeof drawableIndex !== "number" ||
      drawableIndex < 0
    ) {
      return;
    }

    const gl = this.gl;
    const currentProgram = gl.getParameter(
      gl.CURRENT_PROGRAM,
    ) as WebGLProgram | null;
    if (currentProgram === null) {
      return;
    }

    const shaderSet = this._shaderSets.find(
      (set) =>
        set.shaderProgram === currentProgram &&
        set.uniformMultiplyColorLocation !== undefined,
    );
    if (
      shaderSet === undefined ||
      shaderSet.uniformMultiplyColorLocation === null ||
      shaderSet.uniformMultiplyColorLocation === undefined ||
      shaderSet.uniformScreenColorLocation === null ||
      shaderSet.uniformScreenColorLocation === undefined
    ) {
      return;
    }

    const drawables =
      renderer.getModel()._model?.drawables;
    const multiply = readColor(
      drawables?.multiplyColors,
      drawableIndex,
      DEFAULT_MULTIPLY,
    );
    const screen = readColor(
      drawables?.screenColors,
      drawableIndex,
      DEFAULT_SCREEN,
    );
    gl.uniform4f(
      shaderSet.uniformMultiplyColorLocation,
      multiply[0],
      multiply[1],
      multiply[2],
      multiply[3],
    );
    gl.uniform4f(
      shaderSet.uniformScreenColorLocation,
      screen[0],
      screen[1],
      screen[2],
      screen[3],
    );
  };

  // 4. Mirror doDrawModel so the current drawable index is available while
  //    setupShaderProgram binds per-drawable colors.
  rendererProto.doDrawModel = function (
    this: CubismRendererWebGLPrototype,
  ): void {
    this.preDraw();
    if (
      this._clippingManager !== undefined &&
      this._clippingManager !== null
    ) {
      this._clippingManager.setupClippingContext(
        this.getModel(),
        this,
      );
    }

    const model = this.getModel();
    const drawableCount = model.getDrawableCount();
    const renderOrder = model.getDrawableRenderOrders();
    for (let index = 0; index < drawableCount; index += 1) {
      const order = renderOrder[index];
      this._sortedDrawableIndexList[order] = index;
    }

    for (let index = 0; index < drawableCount; index += 1) {
      const drawableIndex =
        this._sortedDrawableIndexList[index];
      if (
        !model.getDrawableDynamicFlagIsVisible(drawableIndex)
      ) {
        continue;
      }
      this.setClippingContextBufferForDraw(
        this._clippingManager !== undefined &&
          this._clippingManager !== null
          ? this._clippingManager
              .getClippingContextListForDraw()[drawableIndex]
          : null,
      );
      this.setIsCulling(
        model.getDrawableCulling(drawableIndex),
      );
      this._colorPatchDrawableIndex = drawableIndex;
      this.drawMesh(
        model.getDrawableTextureIndices(drawableIndex),
        model.getDrawableVertexIndexCount(drawableIndex),
        model.getDrawableVertexCount(drawableIndex),
        model.getDrawableVertexIndices(drawableIndex),
        model.getDrawableVertices(drawableIndex),
        model.getDrawableVertexUvs(drawableIndex),
        model.getDrawableOpacity(drawableIndex),
        model.getDrawableBlendMode(drawableIndex),
        model.getDrawableInvertedMaskBit(drawableIndex),
      );
    }
    this._colorPatchDrawableIndex = -1;
  };

  installed = true;
}

export default ensureCubism4ColorPatch;
