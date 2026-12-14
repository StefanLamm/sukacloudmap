import type {DeliveryMode} from './delivery-mode';
import type {FinalRoadValidation,RoadProvider} from './plan-metrics';
import type {RouteMode,Locks} from './schedule-types';
import type {HistoryReview} from './plan-comparison';

export type Task={delivery_mode?:DeliveryMode;id:string;code:string;name:string;pieces:number;warehouse_id:string;common_unit_price:string|null;longitude?:string;latitude?:string;crs?:string};
export type Vehicle={id:string;plate?:string;max_pieces:number;warehouse_id:string;day_warehouse_id?:string;available:boolean;day_available?:boolean};
export type Stop={task_id:string;arrival_at:string;unload_start_at:string;departure_at:string;wait_seconds:number;pieces:number};
export type Segment={received_at?:number;time_status?:string;source:string;verified:boolean;crs:string;polyline:number[][];meters:number;seconds:number;evidence_hash:string;request?:{coordinate_policy?:string}};
export type RouteRow={vehicle_id:string;plate?:string;task_ids:string[];pieces:number;meters:number;fee:string|null;regional_surcharge?:string;road_verified:boolean;stops:Stop[];segments:Segment[];errors:{message:string}[]};
export type Result={routes:RouteRow[];common:{task_id:string;pieces:number;fee:string|null;reason:string}[];unassigned:{task_id:string;pieces:number;reason:string}[];total_fee:string;fees_complete:boolean;comparison?:{delta:string|null;previous_total:string;current_total?:string;comparable:boolean;input_changed?:boolean;previous_dedicated?:string;current_dedicated?:string;previous_common?:string;current_common?:string};confirmable:boolean;road_source:string;check:{valid:boolean;task_count:number;total_pieces:number;used_vehicles:number;dedicated_fee:string;common_fee:string;issues:{code:string;message:string;task_id?:string}[]};algorithm:{locks?:Locks;optimize_remaining?:boolean;route_mode?:RouteMode|null;root_version?:number|null;road_provider?:RoadProvider;history?:HistoryReview;cost_candidate_pool_optimal?:boolean;first_verified_total_wait_seconds?:number;first_history_match_total_wait_seconds?:number;automatic_dedicated_ids?:string[];mode:string;stop_reason:string;distinct_route_count?:number;elapsed_seconds?:number;total_wait_elapsed_seconds?:number;first_complete_total_wait_seconds?:number;all_common_baseline?:string|null;optimality_proven?:boolean;final_validation?:FinalRoadValidation;cost_certificate?:{lower_bound:string;absolute_gap:string;cost_optimal:boolean}|null;road_stats?:{calls:number;cache_hits:number;dispatch_peak_one_second?:number}}};
export type Input={tasks:Record<string,unknown>[];stores?:Record<string,unknown>[];vehicles:Vehicle[];warehouses:Record<string,unknown>[];delivery_date:string};
export type PlanMeta={
  route_mode?:RouteMode|null; root_version?:number|null; road_provider?:RoadProvider;
  verification_status?:'VERIFIED'|'REFERENCE'|'UNVERIFIED'|'COMMON_ONLY'|'FIXTURE'; parent_id?:string|null;
  id:string;version:number;status:string;total_fee:string;input_changed:boolean;created_at:string;created_by:string;road_source:string;valid:boolean;snapshot_id:string;snapshot_version:number;snapshot_created_at?:string;content_hash:string;note:string;input_fingerprint:string;confirmable:boolean;blocking_issue_count?:number;unassigned_count?:number};
export type Plan=PlanMeta&{input:Input;result:Result};
export type Example={id:string;input:Input;result:Result;notice:string};
