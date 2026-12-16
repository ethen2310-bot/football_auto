const fs=require('node:fs'),vm=require('node:vm')
let js=fs.readFileSync('index.html','utf8').split('<script>')[1].split('</script>')[0]
new vm.Script(js)
vm.runInNewContext(js.slice(0,js.lastIndexOf('start()'))+`
const test=(v)=>{if(!v)throw Error("rule failed")}
const run=(p,o,H,T,U)=>rules({p,o,H,T,U,h:p,a:.2}).hit.split(' ')[0]
test(run(.55,.51,-.5,3,2.75)==='T1')
test(run(.65,.51,-.5,3,2.75)==='M1严')
test(run(.65,.52,-.5,3,3)==='')
test(run(.54999,.68,-1,3)==='G1')
test(run(.65,.67999,1,2.5)==='G2新')
test(run(.65,.69,-1,3.25)==='')
test(run(.6,.51,undefined,3,3)==='')
test(run(.6,.55,.5,3,3)==='')
test(asian('0.80 受半/一 0.96','H')[1]===.75)
test(asian('0.83 2.5/3 1.06','T')[1]===2.75)
test(calc({W:{'皇*':['1/2/3']}},true).p===null)
test(new Set(board.rows.map(x=>x.id)).size===board.rows.length)
board.rows.forEach(classify)
`,{})
