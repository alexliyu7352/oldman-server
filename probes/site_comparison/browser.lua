-- A request as a browser sends it, of a visitor who is signed in.
wrk.headers = {
  ["Host"] = "127.0.0.1", ["Connection"] = "keep-alive", ["Cache-Control"] = "max-age=0",
  ["sec-ch-ua"] = '"Chromium";v="143", "Not A(Brand";v="24"', ["sec-ch-ua-mobile"] = "?0", ["sec-ch-ua-platform"] = '"Linux"',
  ["Upgrade-Insecure-Requests"] = "1", ["User-Agent"] = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
  ["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
  ["Sec-Fetch-Site"] = "same-origin", ["Sec-Fetch-Mode"] = "navigate", ["Sec-Fetch-Dest"] = "document",
  ["Accept-Encoding"] = "gzip, deflate, br", ["Accept-Language"] = "zh-TW,zh;q=0.9,en;q=0.8",
  ["Cookie"] = "session_id=0123456789abcdef0123456789abcdef; csrf_token=" .. string.rep("0f", 32) .. "; language=zh-TW; timezone=Asia/Taipei; theme=dark",
}
