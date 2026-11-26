import { useState } from "react";
import type { Role } from "../api";

const AVATAR_PALETTE: ReadonlyArray<{
  backgroundColor: string;
  color: string;
}> = [
  { backgroundColor: "#dcdff5", color: "#343772" },
  { backgroundColor: "#d6ece8", color: "#1d4f49" },
  { backgroundColor: "#f2dce3", color: "#6e2a3f" },
  { backgroundColor: "#f3e6cc", color: "#5e4315" },
  { backgroundColor: "#d7e6f5", color: "#1f476e" },
  { backgroundColor: "#e8dcf2", color: "#4d2c6b" },
];

function colorPairForRole(roleId: string): {
  backgroundColor: string;
  color: string;
} {
  let hash = 0;
  for (let i = 0; i < roleId.length; i += 1) {
    hash = (hash * 31 + roleId.charCodeAt(i)) >>> 0;
  }
  return AVATAR_PALETTE[hash % AVATAR_PALETTE.length];
}

export function RoleAvatar({
  role,
  size = "sm",
}: {
  role: Pick<Role, "id" | "name" | "avatar">;
  size?: "sm" | "md" | "lg";
}) {
  const [failedSrc, setFailedSrc] = useState<string | null>(null);
  const src = role.avatar ? `virtualmate-avatar://file/${role.avatar}` : null;

  if (src && failedSrc !== src) {
    return (
      <img
        className={`role-avatar avatar-${size}`}
        src={src}
        alt={role.name}
        onError={() => setFailedSrc(src)}
      />
    );
  }

  const initial = Array.from(role.name.trim())[0] ?? "?";
  return (
    <span
      className={`role-avatar avatar-fallback avatar-${size}`}
      style={colorPairForRole(role.id)}
      aria-hidden="true"
    >
      {initial}
    </span>
  );
}
