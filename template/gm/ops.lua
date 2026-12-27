-- gm/ops.lua : support for Lua code generated from GML (see gml/codegen.py). Everything here is a field of
-- the global `gm`: operators whose GML meaning depends on the types at run time, functions bound to
-- an instance, constructors, exceptions, and writes through an object name.

local floor, ceil, abs = math.floor, math.ceil, math.abs
local EPSILON = 0.00001     -- math_get_epsilon()

return function(gm)

-- ------------------------------------------------------------------ operators
-- GML booleans are numbers. Give Lua's booleans the arithmetic they need when the types weren't
-- known to the converter. (Lua can't compare a boolean with a number this way: see gm.eq.)
if debug and debug.setmetatable then
	local num = num
	debug.setmetatable(true, {
		__add = function(a, b) return num(a) + num(b) end,
		__sub = function(a, b) return num(a) - num(b) end,
		__mul = function(a, b) return num(a) * num(b) end,
		__div = function(a, b) return num(a) / num(b) end,
		__unm = function(a) return -num(a) end,
		__lt = function(a, b) return num(a) < num(b) end,
		__le = function(a, b) return num(a) <= num(b) end,
	})
end

function gm.eq(a, b)
	if a == b then return true end
	local ta, tb = type(a), type(b)
	if ta == "boolean" and tb == "number" then a = a and 1 or 0
	elseif ta == "number" and tb == "boolean" then b = b and 1 or 0
	elseif ta ~= "number" or tb ~= "number" then return false end
	return abs(a - b) <= EPSILON
end
function gm.ne(a, b) return not gm.eq(a, b) end

-- `+` adds numbers and joins strings
function gm.add(a, b)
	if type(a) == "string" and type(b) == "string" then return a .. b end
	return a + b
end

-- `div` drops the fraction (towards 0)
function gm.div(a, b)
	local q = a / b
	return q >= 0 and floor(q) or ceil(q)
end

-- Bitwise operators work on 64-bit integers in GML and on 32-bit ones in Lua's bit library, so
-- bigger or negative numbers are handled as two halves.
local band_, bor_, bxor_ = bit.band, bit.bor, bit.bxor
local TWO32 = 4294967296
local function int(v)
	if type(v) == "boolean" then return v and 1 or 0 end
	return v >= 0 and floor(v) or ceil(v)
end
local function bitop(op)
	return function(a, b)
		a, b = int(a), int(b)
		if a >= 0 and b >= 0 and a < 2147483648 and b < 2147483648 then return op(a, b) end
		local lo = op(a % TWO32, b % TWO32) % TWO32
		local hi = op(floor(a / TWO32) % TWO32, floor(b / TWO32) % TWO32) % TWO32
		if hi >= 2147483648 then hi = hi - TWO32 end
		return hi * TWO32 + lo
	end
end
gm.band, gm.bor, gm.bxor = bitop(band_), bitop(bor_), bitop(bxor_)
function gm.bnot(a) return -int(a) - 1 end
function gm.shl(a, n) return int(a) * 2 ^ int(n) end
function gm.shr(a, n) return floor(int(a) / 2 ^ int(n)) end

-- t[k]++ and ++t[k] inside expressions
function gm.post_add(t, k, d) local v = num(t[k]) t[k] = v + d return v end
function gm.pre_add(t, k, d) local v = num(t[k]) + d t[k] = v return v end

-- ------------------------------------------------------------------ writes
-- objX.name = v : all instances of the object; v is evaluated once
function gm.set(target, name, v)
	if type(target) == "table" and rawget(target, "__is_object") then
		gm.each(target, function(t) t[name] = v end)
	else
		target[name] = v
	end
end
-- objX.name[i] = v
function gm.set_index(target, name, i, v)
	gm.each(target, function(t)
		local a = t[name]
		if type(a) ~= "table" then a = {} t[name] = a end
		array_set(a, i, v)
	end)
end
-- a[i, j] = v and a[i][j] = v for arrays that grow by assignment
function gm.array_set2(a, i, j, v)
	local row = a[i]
	if type(row) ~= "table" then row = {} array_set(a, i, row) end
	array_set(row, j, v)
end

-- ------------------------------------------------------------------ functions and self
-- Functions stored in variables are called without self. Those that use it are bound to it when they
-- are created: method(self, function(self, a) ... end).
local bound = setmetatable({}, {__mode = "k"})      -- bound function -> the function taking self
local unbound = setmetatable({}, {__mode = "k"})    -- set of functions that still need a self
local callbacks = setmetatable({}, {__mode = "k"})  -- script function -> wrapper using gm.current

local function leave(current, other, ...)
	gm.current, gm.other = current, other
	return ...
end

function method(ctx, f)
	f = bound[f] or f
	local m = function(...)
		local current, other = gm.current, gm.other
		gm.current, gm.other = ctx, current or ctx
		return leave(current, other, f(ctx, ...))
	end
	bound[m] = f
	return m
end

-- method(ctx, f) where f is any function value: one that doesn't use self stays as it is
function gm.rebind(ctx, f)
	if bound[f] or unbound[f] then return method(ctx, f) end
	return f
end

-- Marks a function whose first parameter is the self it will be bound to
function gm.unbound(f) unbound[f] = true return f end

-- A script function that uses its caller's variables, used as a value
function gm.callback(f)
	local w = callbacks[f]
	if not w then
		w = function(...) return f(gm.current, ...) end
		callbacks[f] = w
		bound[w] = f
	end
	return w
end

function script_execute(f, ...) return f(...) end

-- ------------------------------------------------------------------ structs and constructors
-- struct literal with functions that use self
function gm.struct(t)
	for k, v in pairs(t) do
		if unbound[v] then t[k] = method(t, v) end
	end
	return t
end

local classes = setmetatable({}, {__mode = "k"})        -- constructor -> class
local struct_statics = setmetatable({}, {__mode = "k"}) -- struct -> {static method name -> bound function}

local function class_of(f)
	if type(f) == "string" then f = _G[f] end
	return classes[f]
end

local function find_static(class, k)
	while class do
		local v = class.static[k]
		if v ~= nil then return v, class end
		class = class_of(class.parent)
	end
end

-- gm.constructor(name, function(self, ...) end[, parent[, function(self, static, ...) end]])
-- parent: constructor or the name of a global one. The last function sets the static variables; it
-- runs once, before the first struct is made.
function gm.constructor(name, f, parent, init)
	local class = {name = name, f = f, parent = parent, init = init, static = {}}
	class.mt = {
		__gm_class = class,
		__index = function(t, k)
			local v = find_static(class, k)
			if not unbound[v] then return v end
			local cache = struct_statics[t]
			if not cache then cache = {} struct_statics[t] = cache end
			local m = cache[k]
			if not m then m = method(t, v) cache[k] = m end
			return m
		end,
	}
	-- called without `new`, a constructor is an ordinary function of its caller
	local ctor = function(...) return f(gm.current, ...) end
	classes[ctor] = class
	return ctor
end

-- run a constructor on an existing struct (inheritance)
function gm.construct(ctor, self, ...)
	local class = class_of(ctor)
	if not class then error("not a constructor: " .. tostring(ctor), 2) end
	local init = class.init
	if init then
		class.init = nil
		init(self, class.static, ...)
	end
	class.f(self, ...)
	return self
end

function gm.new(ctor, ...)
	local class = class_of(ctor)
	if not class then error("new: not a constructor: " .. tostring(ctor), 2) end
	return gm.construct(ctor, setmetatable({}, class.mt), ...)
end

-- assignment to a static variable inside its constructor
function gm.set_static(self, k, v)
	local mt = getmetatable(self)
	local _, class = find_static(mt and mt.__gm_class, k)
	if class then class.static[k] = v else self[k] = v end
end

function instanceof(s)
	local mt = type(s) == "table" and getmetatable(s)
	if mt and mt.__gm_class then return mt.__gm_class.name end
	return type(s) == "table" and "struct" or nil
end
function is_instanceof(s, ctor)
	local mt = type(s) == "table" and getmetatable(s)
	local class, want = mt and mt.__gm_class, class_of(ctor)
	while class do
		if class == want then return true end
		class = class_of(class.parent)
	end
	return false
end

-- ------------------------------------------------------------------ exceptions
local THROWN = {__tostring = function(t)
	local v = t.value
	return "uncaught exception: " .. (type(v) == "table" and v.message and tostring(v.message) or str(v))
end}
function gm.throw(v) error(setmetatable({value = v}, THROWN), 0) end

-- ok, exception = gm.try(f). A Lua error becomes a struct like GameMaker's own exceptions.
function gm.try(f)
	local current, other = gm.current, gm.other
	local ok, err = xpcall(f, function(e)
		if type(e) == "table" and getmetatable(e) == THROWN then return e end
		return {message = tostring(e), longMessage = debug.traceback(tostring(e)), script = "", stacktrace = {}}
	end)
	gm.current, gm.other = current, other
	if ok then return true end
	if getmetatable(err) == THROWN then return false, err.value end
	return false, err
end
function gm.rethrow(v) gm.throw(v) end

-- ------------------------------------------------------------------ converter support
-- Script code outside functions runs when every script is loaded, before the first room.
local init_list = {}
function gm.script_init(f) init_list[#init_list + 1] = f end
function gm.run_script_init()
	for _, f in ipairs(init_list) do
		local ok, err = xpcall(f, debug.traceback)
		if not ok then gm.report("script", err) end
	end
	init_list = {}
end

-- A GML function or variable that the runtime doesn't have: reported once, evaluates to undefined
local warned = {}
function gm.unsupported(name)
	if not warned[name] then
		warned[name] = true
		print("WARNING: '" .. tostring(name) .. "' is not supported by the gm2defold runtime")
	end
	return nil
end

end
