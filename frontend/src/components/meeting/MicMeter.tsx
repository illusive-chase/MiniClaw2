export function MicMeter({ level, recording }: { level: number; recording: boolean }) {
  const width = recording ? Math.max(4, Math.round(Math.min(1, level) * 100)) : 0;
  return (
    <div className="flex h-1.5 w-full overflow-hidden rounded-full bg-surface-sunken" aria-hidden="true">
      <div
        className={
          "h-full rounded-full transition-[width] duration-75 " +
          (recording ? "bg-brand" : "bg-transparent")
        }
        style={{ width: `${width}%` }}
      />
    </div>
  );
}
