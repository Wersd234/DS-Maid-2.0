import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import type {
  Live2dAccessoryName,
  Live2dBodySize,
  Live2dMotionPreset,
} from "../engine/IAvatarRenderer";
import { useAppStore } from "../store/useAppStore";

const ACCESSORY_GLASSES: readonly Live2dAccessoryName[] = [
  "黑框眼镜",
  "单片眼镜",
];

const ACCESSORY_SWITCHES: ReadonlyArray<{
  name: Live2dAccessoryName;
  label: string;
  title: string;
}> = [
  {
    name: "尾巴开关",
    label: "尾巴",
    title: "开启 = 显示尾巴，关闭 = 隐藏尾巴",
  },
  { name: "裙子切换", label: "裙子切换", title: "切换裙子长度" },
  { name: "胸口衣服", label: "胸口衣服", title: "切换胸口衣服" },
  { name: "脱鞋", label: "脱鞋", title: "切换鞋子" },
  { name: "钢盆", label: "钢盆", title: "切换钢盆配件" },
];

const BODY_SIZES: readonly Live2dBodySize[] = [
  "默认体型",
  "体型1",
  "体型2",
];

const EMOTION_EXPRESSIONS: readonly string[] = [
  "屑屑眼",
  "黑脸",
  "加载",
  "爱心眼",
  "＞＜",
  "脸红",
  "流泪",
  "流冷汗",
  "圈圈眼",
  "兔牙",
  "前倾",
];

const MOTION_PRESETS: ReadonlyArray<{
  preset: Live2dMotionPreset;
  label: string;
  title: string;
}> = [
  { preset: "wave", label: "举手", title: "播放抬手 / 放手动作" },
  { preset: "finger", label: "竖食指", title: "播放竖起手指动作" },
  { preset: "grass", label: "狗尾草", title: "播放狗尾草动作" },
  { preset: "detach", label: "脱袖", title: "播放脱捕动作（原文件：脱捕.motion3.json）" },
];

export function Live2dWardrobePopover() {
  const renderMode = useAppStore((state) => state.renderMode);
  const renderer = useAppStore((state) => state.avatarRenderer);
  const avatarAppearance = useAppStore(
    (state) => state.avatarAppearance,
  );

  const [open, setOpen] = useState(false);
  const [anchor, setAnchor] = useState<{
    top: number;
    right: number;
  } | null>(null);
  const [accessories, setAccessories] = useState<string[]>([]);
  const [bodySize, setBodySize] =
    useState<Live2dBodySize>("默认体型");
  const [emotionExpression, setEmotionExpression] =
    useState<string | null>(null);

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (renderMode !== "live2d") {
      setOpen(false);
    }
  }, [renderMode]);

  useEffect(() => {
    const state = renderer?.getWardrobeState?.();
    if (state === undefined) {
      setAccessories([]);
      setBodySize("默认体型");
      setEmotionExpression(null);
      return;
    }
    setAccessories(state.accessories);
    setBodySize(state.bodySize);
    setEmotionExpression(state.emotionExpression);
  }, [renderer]);

  useEffect(() => {
    if (avatarAppearance === null) {
      return;
    }
    const switchNames = new Set<string>(
      ACCESSORY_SWITCHES.map((item) => item.name),
    );
    setAccessories((current) => {
      let next = [...current];
      for (const [rawName, enabled] of Object.entries(
        avatarAppearance.accessories,
      )) {
        if (rawName === "前倾") {
          continue;
        }
        const name =
          rawName === "尾巴" ? "尾巴开关" : rawName;
        if (
          ACCESSORY_GLASSES.includes(
            name as Live2dAccessoryName,
          )
        ) {
          if (enabled) {
            next = next.filter(
              (item) =>
                item === name ||
                !ACCESSORY_GLASSES.includes(
                  item as Live2dAccessoryName,
                ),
            );
            if (!next.includes(name)) {
              next.push(name);
            }
          } else {
            next = next.filter((item) => item !== name);
          }
        } else if (switchNames.has(name)) {
          if (enabled) {
            if (!next.includes(name)) {
              next.push(name);
            }
          } else {
            next = next.filter((item) => item !== name);
          }
        }
      }
      return next;
    });

    if (avatarAppearance.body_type !== null) {
      setBodySize(avatarAppearance.body_type);
    }

    for (const [rawName, enabled] of Object.entries(
      avatarAppearance.accessories,
    )) {
      if (rawName === "前倾") {
        if (enabled) {
          setEmotionExpression("前倾");
        } else {
          setEmotionExpression((current) =>
            current === "前倾" ? null : current,
          );
        }
      }
    }

    if (avatarAppearance.reset_expression) {
      setEmotionExpression(null);
    } else if (avatarAppearance.expression !== null) {
      setEmotionExpression(
        avatarAppearance.expression === "> <"
          ? "＞＜"
          : avatarAppearance.expression,
      );
    }
  }, [avatarAppearance]);

  useEffect(() => {
    if (!open) {
      return;
    }
    const updateAnchor = () => {
      const rect = triggerRef.current?.getBoundingClientRect();
      if (!rect) {
        return;
      }
      setAnchor({
        top: rect.bottom + 8,
        right: Math.max(16, window.innerWidth - rect.right),
      });
    };
    updateAnchor();
    window.addEventListener("resize", updateAnchor);
    return () => {
      window.removeEventListener("resize", updateAnchor);
    };
  }, [open]);

  useEffect(() => {
    if (!open) {
      return;
    }
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target;
      if (!(target instanceof Node)) {
        return;
      }
      if (
        triggerRef.current?.contains(target) ||
        popoverRef.current?.contains(target)
      ) {
        return;
      }
      setOpen(false);
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setOpen(false);
      }
    };
    document.addEventListener("pointerdown", handlePointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener(
        "pointerdown",
        handlePointerDown,
      );
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [open]);

  if (renderMode !== "live2d") {
    return null;
  }

  const toggleAccessory = (
    name: Live2dAccessoryName,
  ): void => {
    const enabled = !accessories.includes(name);
    renderer?.setAccessory?.(name, enabled);
    setAccessories((current) => {
      if (ACCESSORY_GLASSES.includes(name)) {
        const withoutGlasses = current.filter(
          (item) =>
            !ACCESSORY_GLASSES.includes(
              item as Live2dAccessoryName,
            ),
        );
        return enabled
          ? [...withoutGlasses, name]
          : withoutGlasses;
      }
      if (enabled) {
        return current.includes(name)
          ? current
          : [...current, name];
      }
      return current.filter((item) => item !== name);
    });
  };

  const selectBodySize = (size: Live2dBodySize): void => {
    renderer?.setBodySize?.(size);
    setBodySize(size);
  };

  const applyEmotion = (name: string): void => {
    renderer?.applyEmotionExpression?.(name);
    setEmotionExpression(name);
  };

  const resetEmotion = (): void => {
    renderer?.resetEmotionExpression?.();
    setEmotionExpression(null);
  };

  const playMotion = (preset: Live2dMotionPreset): void => {
    renderer?.playMotionPreset?.(preset);
  };

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        className={`glass-pill top-action-button wardrobe-trigger rounded-full px-2.5 py-1.5 text-[11px] font-medium ${
          open ? "top-action-active" : ""
        }`}
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
        aria-controls="live2d-wardrobe-popover"
        title="✨ 换装 · Live2D 穿搭、配件与动作试演"
      >
        <span>✨ 换装</span>
      </button>

      {open && anchor !== null
        ? createPortal(
            <div
              id="live2d-wardrobe-popover"
              ref={popoverRef}
              className="wardrobe-popover"
              style={{
                top: anchor.top,
                right: anchor.right,
              }}
              role="dialog"
              aria-modal="false"
              aria-label="Live2D 换装与表情试演"
            >
              <div className="wardrobe-popover-eyebrow">
                WARDROBE · LIVE2D
              </div>
              <p className="wardrobe-popover-title">✨ 换装</p>

              <p className="wardrobe-section-title">
                穿搭与配件开关
              </p>
              <div className="wardrobe-grid">
                {ACCESSORY_GLASSES.map((name) => (
                  <button
                    key={name}
                    type="button"
                    className={`wardrobe-chip ${
                      accessories.includes(name)
                        ? "wardrobe-chip-active"
                        : ""
                    }`}
                    onClick={() => toggleAccessory(name)}
                    aria-pressed={accessories.includes(name)}
                  >
                    {name}
                  </button>
                ))}
                {ACCESSORY_SWITCHES.map((item) => (
                  <button
                    key={item.name}
                    type="button"
                    className={`wardrobe-chip ${
                      accessories.includes(item.name)
                        ? "wardrobe-chip-active"
                        : ""
                    }`}
                    onClick={() => toggleAccessory(item.name)}
                    aria-pressed={accessories.includes(item.name)}
                    title={item.title}
                  >
                    {item.label}
                  </button>
                ))}
                {BODY_SIZES.map((size) => (
                  <button
                    key={size}
                    type="button"
                    className={`wardrobe-chip ${
                      bodySize === size
                        ? "wardrobe-chip-active"
                        : ""
                    }`}
                    onClick={() => selectBodySize(size)}
                    aria-pressed={bodySize === size}
                  >
                    {size}
                  </button>
                ))}
              </div>

              <p className="wardrobe-section-title">
                情绪与动作试演
              </p>
              <div className="wardrobe-grid">
                {EMOTION_EXPRESSIONS.map((name) => (
                  <button
                    key={name}
                    type="button"
                    className={`wardrobe-chip ${
                      emotionExpression === name
                        ? "wardrobe-chip-active"
                        : ""
                    }`}
                    onClick={() => applyEmotion(name)}
                    aria-pressed={emotionExpression === name}
                  >
                    {name}
                  </button>
                ))}
                {MOTION_PRESETS.map((motion) => (
                  <button
                    key={motion.preset}
                    type="button"
                    className="wardrobe-chip"
                    onClick={() => playMotion(motion.preset)}
                    title={motion.title}
                  >
                    {motion.label}
                  </button>
                ))}
                <button
                  type="button"
                  className="wardrobe-chip wardrobe-chip-reset"
                  onClick={resetEmotion}
                >
                  重置表情
                </button>
              </div>
            </div>,
            document.body,
          )
        : null}
    </>
  );
}

export default Live2dWardrobePopover;
