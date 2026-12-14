import {roadName} from './plan-metrics';
import type {Input, PlanMeta, Result, Task} from './plan-types';
import type {Choice} from './plan-draft';

export type Locks = {vehicle: string[]; order: string[]; routes: string[]; mode: string[]};
export type Insertion = {
  position: number; delta_meters: number | null; delta_fee: string | null; feasible: boolean; notice: string;
};
export type WorkbenchProps = {
  tasks: Task[]; input: Input; result: Result; preview?: Result;
  choices: Record<string, Choice>; locks: Locks; busy: boolean;
  selected: string[]; onSelect: (ids: string[]) => void;
  focusLine?:number; providerChanged?:boolean;
  vehicleId: string; onVehicle: (id: string) => void;
  onChange: (next: Record<string, Choice>, description: string, locks?: Locks) => void;
  recommend?: (task_id: string, vehicle_id: string) => Promise<Insertion[]>;
};
export function noLocks(): Locks { return {vehicle: [], order: [], routes: [], mode: []}; }
export type RouteMode = 'DRIVING' | 'TRUCK';
export function modeLabel(value?: RouteMode | null) {
  return value === 'DRIVING' ? '普通驾车' : value === 'TRUCK' ? '货车' : '路径方式未记录';
}
const verification = {VERIFIED:'已核验',REFERENCE:'参考路线，待核验',UNVERIFIED:'未核验',COMMON_ONLY:'全共配',FIXTURE:'模拟道路'};
export function planOrigin(plan:PlanMeta) {
  return [modeLabel(plan.route_mode), plan.road_provider && roadName(plan.road_provider),
    plan.root_version && '总规划 V'+plan.root_version, plan.verification_status && verification[plan.verification_status]]
    .filter(Boolean).join(' · ');
}
