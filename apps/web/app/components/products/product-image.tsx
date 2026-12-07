"use client";

import Image from "next/image";
import { Package } from "lucide-react";
import { useState } from "react";

export function ProductImage({ src, alt, sizes = "(max-width: 640px) 100vw, (max-width: 1280px) 45vw, 30vw" }: {
  src: string | null;
  alt: string;
  sizes?: string;
}) {
  const [failed, setFailed] = useState(false);

  if (!src || failed) {
    return (
      <div className="absolute inset-0 grid place-items-center bg-[var(--accent-soft)] text-[var(--accent)]" aria-hidden="true">
        <Package size={44} strokeWidth={1.2} />
      </div>
    );
  }

  return (
    <Image
      src={src}
      alt={alt}
      fill
      sizes={sizes}
      onError={() => setFailed(true)}
      className="object-cover"
    />
  );
}
