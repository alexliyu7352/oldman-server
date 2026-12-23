-- A different user in every request, so that no cache keyed by the path answers.
local thread = 0
function setup(t) t:set("seed", thread); thread = thread + 1 end
function init() math.randomseed(seed + 1) end
function request() return wrk.format("GET", "/user/" .. math.random(0, 999999)) end
