import { useEffect, useRef, useState } from "react";
import { CircleAlert, LoaderCircle, Pause, Play } from "lucide-react";

import type { MeetingVoiceStatus } from "../../meeting";

function formatDuration(ms: number): string {
  const seconds = Math.max(0, Math.round(ms / 1000));
  const minutes = Math.floor(seconds / 60);
  return `${minutes}:${String(seconds % 60).padStart(2, "0")}`;
}

/** A chat-style voice message: replay the recording, read its transcript. */
export function VoiceMessage({
  src,
  durationMs,
  text,
  status,
  error,
}: {
  src: string;
  durationMs: number;
  text: string;
  status: MeetingVoiceStatus;
  error?: string;
}) {
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const [playing, setPlaying] = useState(false);
  const [elapsedMs, setElapsedMs] = useState(0);
  const totalMs = durationMs > 0 ? durationMs : 0;
  const progress = totalMs > 0 ? Math.min(1, elapsedMs / totalMs) : 0;

  useEffect(() => {
    setPlaying(false);
    setElapsedMs(0);
  }, [src]);

  const toggle = () => {
    const audio = audioRef.current;
    if (!audio) return;
    if (playing) {
      audio.pause();
      return;
    }
    void audio.play().catch(() => setPlaying(false));
  };

  const seek = (event: React.MouseEvent<HTMLDivElement>) => {
    const audio = audioRef.current;
    if (!audio || !totalMs) return;
    const rect = event.currentTarget.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
    const nextMs = ratio * totalMs;
    try {
      audio.currentTime = nextMs / 1000;
    } catch {
      /* metadata not ready yet */
    }
    setElapsedMs(nextMs);
  };

  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={toggle}
          className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-brand text-white transition hover:brightness-95"
          title={playing ? "暂停播放" : "播放语音"}
          aria-label={playing ? "暂停播放" : "播放语音"}
        >
          {playing ? <Pause size={12} /> : <Play size={12} />}
        </button>
        <div className="flex min-w-[110px] flex-1 flex-col gap-1">
          <div
            className="relative h-1.5 cursor-pointer overflow-hidden rounded-full bg-surface"
            onClick={seek}
            role="progressbar"
            aria-label="语音播放进度"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.round(progress * 100)}
          >
            <div
              className="h-full rounded-full bg-brand"
              style={{ width: `${Math.round(progress * 100)}%` }}
            />
          </div>
          <div className="flex items-center justify-between text-[10px] text-ink-subtle">
            <span>{formatDuration(elapsedMs)}</span>
            <span>{formatDuration(totalMs)}</span>
          </div>
        </div>
      </div>
      <audio
        ref={audioRef}
        src={src}
        preload="metadata"
        onPlay={() => setPlaying(true)}
        onPause={() => setPlaying(false)}
        onEnded={() => {
          setPlaying(false);
          setElapsedMs(0);
        }}
        onTimeUpdate={(event) => {
          setElapsedMs(Math.round(event.currentTarget.currentTime * 1000));
        }}
      />
      {status === "transcribing" ? (
        <div className="flex items-center gap-1 text-[11px] text-ink-subtle">
          <LoaderCircle size={11} className="animate-spin" /> 转写中…
        </div>
      ) : status === "error" ? (
        <div className="flex items-start gap-1 text-[11px] text-state-error">
          <CircleAlert size={11} className="mt-0.5 shrink-0" />
          <span className="break-words">转写失败：{error || "未知错误"}</span>
        </div>
      ) : text ? (
        <div className="whitespace-pre-wrap break-words text-[12px] leading-relaxed text-brand-ink">
          {text}
        </div>
      ) : null}
    </div>
  );
}
