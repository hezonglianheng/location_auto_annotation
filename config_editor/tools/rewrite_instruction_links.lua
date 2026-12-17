-- 将说明 Markdown 转换为离线文档时整理链接：
-- 1. http/https/mailto 外部链接保留，并设置 target 与 rel；
-- 2. 页内锚点 #... 原样保留；
-- 3. dependency_rules.md / role_lexeme.md 改写为同目录的 .html 文档；
-- 4. 其他相对仓库路径不生成会 404 的链接，只保留文字并标记仓库路径。
-- 兼容 Pandoc 2.12（pandoc-types 1.22）的 Lua filter API。

local function is_external(target)
  local lower = target:lower()
  return lower:match("^https?://") ~= nil or lower:match("^mailto:") ~= nil
end

local function split_target(target)
  local path, suffix = target:match("^([^#?]*)(.*)$")
  return path or target, suffix or ""
end

local function doc_name(path)
  -- 去掉开头的 ./，兼容 dependency_rules.md、./dependency_rules.md 这类写法。
  local normalized = path:gsub("^%./", "")
  if normalized == "dependency_rules.md" then
    return "dependency_rules"
  end
  if normalized == "role_lexeme.md" then
    return "role_lexeme"
  end
  return nil
end

function Link(el)
  local target = el.target

  if is_external(target) then
    el.attributes["target"] = "_blank"
    el.attributes["rel"] = "noopener noreferrer"
    return el
  end

  if target:sub(1, 1) == "#" then
    return el
  end

  local path, suffix = split_target(target)
  local name = doc_name(path)
  if name then
    el.target = name .. ".html" .. suffix
    return el
  end

  -- 其他相对路径（包括 ../、仓库内目录、带 # 的路径等）改为不可点击的仓库路径标记。
  return pandoc.Span(
    el.content,
    pandoc.Attr("", { "ce-repo-path" }, { title = "仓库路径：" .. target })
  )
end

-- 为宽表格增加横向滚动容器；样式见 resource/css/editor_instruction.css。
function Table(el)
  return pandoc.Div({ el }, pandoc.Attr("", { "ce-table-wrap" }, {}))
end
