// Only an invalidation signal crosses tabs. Never include profile data or keys.
const channelName='suka-map-provider';
export function onMapProviderApplied(listener:()=>void):()=>void{
  try{
    const channel=new BroadcastChannel(channelName);
    channel.onmessage=e=>{if(e.data==='applied')listener();};
    return ()=>channel.close();
  }catch{return ()=>{};} // Older browsers and storage partitioning may disable notifications.
}

export function notifyMapProviderApplied(){
  try{
    const channel=new BroadcastChannel(channelName);
    channel.postMessage('applied');
    channel.close();
  }catch{/* Applying on the server and reloading this page do not depend on notifications. */}
}
