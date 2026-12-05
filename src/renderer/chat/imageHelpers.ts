import type { ImageMimeType, ModelsState } from "../api";

export const MAX_PENDING_IMAGES = 4;
export const MAX_RAW_IMAGE_BYTES = 20 * 1024 * 1024;
export const MAX_IMAGE_LABEL_CHARS = 120;

export const ACCEPTED_IMAGE_MIME_TYPES: readonly ImageMimeType[] = [
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/gif",
] as const;

const EXTENSION_TO_MIME: Record<string, ImageMimeType> = {
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".gif": "image/gif",
};

export interface PendingImage {
  id: string;
  label: string;
  mimeType: ImageMimeType;
  base64: string;
  previewUrl: string;
  sizeBytes: number;
}

export interface ImageCandidateMeta {
  name: string;
  type: string;
  size: number;
}

export interface PlannedImageAddition {
  index: number;
  mimeType: ImageMimeType;
  label: string;
}

export interface ImageAdditionPlan {
  accepted: PlannedImageAddition[];
  error: string | null;
}

export interface VisionCapabilityStatus {
  enabled: boolean;
  mode: "direct" | "bridge" | "env" | "none";
  hasVisionProfiles: boolean;
}

export function resolveCandidateImageMime(
  type: string,
  name: string,
): ImageMimeType | null {
  const normalizedType = type.trim().toLowerCase();
  if (normalizedType === "image/jpg") {
    return "image/jpeg";
  }
  if (
    (ACCEPTED_IMAGE_MIME_TYPES as readonly string[]).includes(normalizedType)
  ) {
    return normalizedType as ImageMimeType;
  }
  if (!normalizedType) {
    const lowerName = name.trim().toLowerCase();
    const dot = lowerName.lastIndexOf(".");
    if (dot !== -1) {
      return EXTENSION_TO_MIME[lowerName.slice(dot)] ?? null;
    }
  }
  return null;
}

export function normalizeImageLabel(name: string): string {
  const cleaned = name.trim().replace(/\s+/g, " ");
  if (cleaned.length <= MAX_IMAGE_LABEL_CHARS) {
    return cleaned;
  }
  return cleaned.slice(0, MAX_IMAGE_LABEL_CHARS).trimEnd();
}

export function planImageAdditions(
  existingCount: number,
  candidates: ReadonlyArray<ImageCandidateMeta>,
): ImageAdditionPlan {
  const remaining = Math.max(0, MAX_PENDING_IMAGES - existingCount);
  if (remaining === 0) {
    return {
      accepted: [],
      error: `单条消息最多只能附带 ${MAX_PENDING_IMAGES} 张图片。`,
    };
  }

  const accepted: PlannedImageAddition[] = [];
  const errors: string[] = [];

  for (let i = 0; i < candidates.length; i += 1) {
    if (accepted.length >= remaining) {
      errors.push(
        `单条消息最多只能附带 ${MAX_PENDING_IMAGES} 张图片，已跳过多余图片。`,
      );
      break;
    }
    const candidate = candidates[i];
    const mimeType = resolveCandidateImageMime(candidate.type, candidate.name);
    if (!mimeType) {
      errors.push("仅支持 PNG、JPEG、WebP 或 GIF 格式的图片。");
      continue;
    }
    if (candidate.size <= 0) {
      errors.push("图片文件为空，无法添加。");
      continue;
    }
    if (candidate.size > MAX_RAW_IMAGE_BYTES) {
      errors.push("单张图片大小不能超过 20 MB。");
      continue;
    }
    accepted.push({
      index: i,
      mimeType,
      label: normalizeImageLabel(candidate.name),
    });
  }

  return {
    accepted,
    error: errors[0] ?? null,
  };
}

export function resolveVisionCapability(
  modelsState: ModelsState | null,
): VisionCapabilityStatus {
  if (!modelsState) {
    return { enabled: false, mode: "none", hasVisionProfiles: false };
  }

  const visionProfiles = modelsState.models.filter(
    (item) => item.supports_vision,
  );
  const hasVisionProfiles = visionProfiles.length > 0;

  if (modelsState.models.length > 0) {
    const activeChatModel =
      modelsState.models.find(
        (item) => item.id === modelsState.active_chat_model_id,
      ) ?? modelsState.models[0];
    const validVisionModel = modelsState.vision_model_id
      ? (visionProfiles.find(
          (item) => item.id === modelsState.vision_model_id,
        ) ?? null)
      : null;

    if (validVisionModel) {
      return {
        enabled: true,
        mode: validVisionModel.id === activeChatModel.id ? "direct" : "bridge",
        hasVisionProfiles,
      };
    }

    if (
      modelsState.vision_model_id === null &&
      activeChatModel.supports_vision
    ) {
      return {
        enabled: true,
        mode: "direct",
        hasVisionProfiles,
      };
    }

    return {
      enabled: false,
      mode: "none",
      hasVisionProfiles,
    };
  }

  if (modelsState.env_fallback.vision_enabled) {
    return {
      enabled: true,
      mode: "env",
      hasVisionProfiles: false,
    };
  }

  return {
    enabled: false,
    mode: "none",
    hasVisionProfiles: false,
  };
}
