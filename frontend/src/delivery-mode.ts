export type DeliveryMode = 'DEDICATED_ONLY' | 'COMMON_ONLY' | 'AUTO';

const labels: Record<DeliveryMode,string> = {
  DEDICATED_ONLY:'专车配送',
  COMMON_ONLY:'共配',
  AUTO:'专车+共配',
};

export const deliveryModeOptions = Object.entries(labels);
export function deliveryModeLabel(mode?:DeliveryMode){
  return labels[mode??'AUTO'];
}
export function deliveryModeHint(mode:string){
  if(mode==='DEDICATED_ONLY')return '仅安排专车，不使用共配单价。';
  if(mode==='COMMON_ONLY')return '仅安排共配，不使用专车报价。';
  return '自动规划时，根据费用在可行的专车和共配方案中选择。';
}
