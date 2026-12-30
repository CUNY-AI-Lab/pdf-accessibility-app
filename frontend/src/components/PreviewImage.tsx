import { useMachine } from "../hooks/useMachine";
import { imageTransition, initialImage } from "../state/image";

interface PreviewImageProps {
  src?: string | null;
  highlights?: number[][];
  alt: string;
  title: string;
  href?: string | null;
  fallbackText?: string;
  imageClassName?: string;
}

interface PreviewImageAssetProps {
  src?: string | null;
  highlights?: number[][];
  alt: string;
  directHref: string | null;
  fallbackText: string;
  imageClassName: string;
}

function PreviewImageAsset({
  src,
  alt,
  directHref,
  fallbackText,
  imageClassName,
  highlights,
}: PreviewImageAssetProps) {
  const imageState = useMachine(initialImage(src), imageTransition);
  const { status: loadState, attempt } = imageState.state;

  if (!src || loadState === "missing" || loadState === "failed") {
    return (
      <div className="rounded-lg border border-line bg-page p-3">
        <p className="text-xs text-ink-muted">{fallbackText}</p>
        {loadState === "failed" && <button type="button" onClick={() => imageState.send({ type: "retry" })} className="link mr-3">Retry preview</button>}
        {directHref && (
          <a
            href={directHref}
            target="_blank"
            rel="noreferrer"
            className="link mt-2"
          >
            Open direct preview
          </a>
        )}
      </div>
    );
  }

  const image = (
    <div className="relative">
      {loadState === "loading" && (
        <div className="absolute inset-0 animate-pulse rounded-md border border-line bg-tint" />
      )}
      <img
        key={attempt}
        src={src}
        alt={alt}
        loading="lazy"
        onLoad={() => imageState.send({ type: "loaded", source: src, attempt })}
        onError={() => imageState.send({ type: "failed", source: src, attempt })}
        className={imageClassName}
      />
      {loadState === "loaded" && highlights?.map(([x, y, w, h], index) => (
        <span key={index} aria-hidden="true" className="pointer-events-none absolute border-2 border-red-700 bg-yellow-300/20"
          style={{ left: `${100*x}%`, top: `${100*y}%`, width: `${100*w}%`, height: `${100*h}%` }} />
      ))}
    </div>
  );

  if (directHref) {
    return (
      <a
        href={directHref}
        target="_blank"
        rel="noreferrer"
        className="block"
      >
        {image}
      </a>
    );
  }

  return image;
}

export default function PreviewImage({
  src,
  alt,
  title,
  href,
  highlights,
  fallbackText = "Preview unavailable right now. Open the direct preview link and try again.",
  imageClassName = "w-full rounded-md border border-line bg-tint object-cover",
}: PreviewImageProps) {
  const directHref = href ?? src ?? null;

  const body = (
    <>
      <p className="text-xs font-semibold text-ink-muted mb-2">
        {title}
      </p>
      <PreviewImageAsset
        key={src ?? "missing-preview"}
        src={src}
        alt={alt}
        directHref={directHref}
        fallbackText={fallbackText}
        highlights={highlights}
        imageClassName={imageClassName}
      />
    </>
  );

  return <div className="rounded-lg border border-line bg-tint p-2">{body}</div>;
}
