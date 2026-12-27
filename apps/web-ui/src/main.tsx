import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { BrowserRouter } from 'react-router-dom'
import { App } from './App'
// 順序就是 cascade 的順序：ui-kit 的 token 與共用元件在最前面，各頁的樣式蓋在上面
import '@ponywen0819/ui-kit/styles.css'
import './styles/theme.css'
import './styles/report.css'
import './styles/feedback-page.css'
import './styles/report-list.css'
import './styles/ask.css'
import './styles/kg.css'
import './styles/ops.css'

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <BrowserRouter>
      <App />
    </BrowserRouter>
  </StrictMode>,
)
