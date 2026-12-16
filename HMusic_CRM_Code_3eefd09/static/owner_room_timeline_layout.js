/* Separate simultaneous events into columns. Touching intervals share a column. */
function layoutRoomEvents(events) {
  const minute = s => Number(s.slice(0,2))*60+Number(s.slice(3,5));
  const sorted = events.map((event,index)=>({event,index,start:minute(event.start),end:minute(event.end)})).sort((a,b)=>a.start-b.start||a.end-b.end||a.index-b.index);
  let group=[],groupEnd=-1,columns=[];const result=[];
  function flush(){for(const item of group)result.push({...item.event,column:item.column,columns:columns.length,overlap:columns.length>1});group=[];columns=[];}
  for(const item of sorted){if(group.length&&item.start>=groupEnd)flush();if(!group.length)groupEnd=item.end;let col=columns.findIndex(end=>end<=item.start);if(col<0)col=columns.length;columns[col]=item.end;item.column=col;group.push(item);groupEnd=Math.max(groupEnd,item.end);}flush();return result;
}
if(typeof module!=='undefined')module.exports={layoutRoomEvents};
