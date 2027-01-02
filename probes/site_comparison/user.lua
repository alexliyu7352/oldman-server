-- A URL that is different in every request.
local n = 0
function setup(thread) n = n + 1; thread:set("seed", n) end
function init() math.randomseed(seed * 7919) end
function request() return wrk.format("GET", "/user/" .. math.random(1, 1000000)) end
