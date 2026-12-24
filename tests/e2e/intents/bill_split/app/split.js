// What each person pays, to the cent, or a dash while there is nobody to split between.
function each(bill, tip, people) {
  if (!(Number(people) >= 1)) return '–';
  return (Number(bill) * (1 + Number(tip) / 100) / Number(people)).toFixed(2);
}
globalThis.each = each;
