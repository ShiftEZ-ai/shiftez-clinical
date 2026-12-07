/** A focused control as keepFocus remembers it across a redraw: what it is (role, else element and input type),
 *  what it is called (its accessible name), the row it sits in (a stable id such as data-shift; '' outside one)
 *  and an optional stable key (data-focus-key) for toolbar or column controls whose accessible name changes. */
export type ControlKey={kind:string;name:string;row:string;key?:string};
/** Which of `found` is the control `had` (its index, or -1): first a unique matching stable key of the same kind
 *  (in the same row when present), else the same kind and name; where that name repeats, the one in the same row.
 *  A repeated key or name is never guessed (-1: focus is not moved). A control the redraw renamed (a duty chip a
 *  rota check marks as breaking a rule) is the only one of its kind in its row. */
export function sameControl(had:ControlKey,found:readonly ControlKey[]):number{
  if(had.key){
    const byKey=found.flatMap((k,i)=>k.kind===had.kind&&k.key===had.key?[i]:[]);
    const keyInRow=had.row?byKey.filter(i=>found[i].row===had.row):[];
    if(keyInRow.length===1)return keyInRow[0];
    if(!keyInRow.length&&byKey.length===1)return byKey[0];
  }
  const same=found.flatMap((k,i)=>k.kind===had.kind&&k.name===had.name?[i]:[]);
  const inRow=had.row?same.filter(i=>found[i].row===had.row):[];
  if(inRow.length||same.length)return inRow[0]??(same.length===1?same[0]:-1);
  const renamed=had.row?found.flatMap((k,i)=>k.kind===had.kind&&k.row===had.row?[i]:[]):[];
  return renamed.length===1?renamed[0]:-1;
}
