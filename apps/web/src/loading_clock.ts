/** Elapsed time as m:ss ("1:12", "12:05"); never an estimate of what is left. */
export const loadingClock=(ms:number)=>{const s=Math.max(0,Math.floor(ms/1000));return `${Math.floor(s/60)}:${String(s%60).padStart(2,'0')}`;};
