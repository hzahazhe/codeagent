/** Run timeline: visualizes events grouped by phase. */
import type { RunEvent } from "./run-stream-store";

interface TimelineGroup {
  phase: string;
  events: RunEvent[];
}

function groupEvents(events: RunEvent[]): TimelineGroup[] {
  const phaseMap: Record<string, RunEvent[]> = {};

  for (const event of events) {
    const phase = event.type.split(".")[0] ?? "other";
    const existing = phaseMap[phase];
    if (existing) {
      existing.push(event);
    } else {
      phaseMap[phase] = [event];
    }
  }

  return Object.entries(phaseMap).map(([phase, evts]) => ({ phase, events: evts }));
}

const PHASE_LABELS: Record<string, string> = {
  run: "Lifecycle",
  node: "Graph Nodes",
  tool: "Tools",
  approval: "Approvals",
  artifact: "Artifacts",
  usage: "Usage",
  stream: "Streaming",
};

interface RunTimelineProps {
  events: RunEvent[];
}

export function RunTimeline({ events }: RunTimelineProps) {
  const groups = groupEvents(events);

  if (groups.length === 0) {
    return (
      <div className="rounded-lg border border-dashed border-gray-300 p-6 text-center text-gray-500">
        No events yet. Run is queued or starting...
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <h2 className="text-lg font-bold">Timeline</h2>
      <div className="flex flex-col gap-2">
        {groups.map((group) => (
          <div key={group.phase} className="rounded-lg border border-gray-200 p-3">
            <div className="mb-2 flex items-center justify-between">
              <h3 className="text-sm font-semibold text-gray-700">
                {PHASE_LABELS[group.phase] ?? group.phase}
              </h3>
              <span className="text-xs text-gray-400">{group.events.length} events</span>
            </div>
            <ul className="space-y-1">
              {group.events.slice(0, 8).map((event) => (
                <li key={event.id} className="flex items-start gap-2 text-sm">
                  <span className="mt-0.5 h-2 w-2 shrink-0 rounded-full bg-blue-400" />
                  <span className="font-mono text-xs text-gray-500">{event.type}</span>
                  <span className="text-gray-600">
                    {JSON.stringify(event.payload).slice(0, 80)}
                  </span>
                </li>
              ))}
              {group.events.length > 8 && (
                <li className="text-xs text-gray-400 italic">
                  ... {group.events.length - 8} more events
                </li>
              )}
            </ul>
          </div>
        ))}
      </div>
    </div>
  );
}