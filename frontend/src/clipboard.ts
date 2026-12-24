import { tr } from './i18n'
import { toastError } from './toast'

// navigator.clipboard есть только в защищенном контексте: у панели на http по IP его нет, и сама
// запись может отказать. "Скопировано" - только когда правда скопировано, иначе в терминал вставят
// то, что лежало в буфере раньше
export async function copyText(text: string): Promise<boolean> {
  try {
    if (!navigator.clipboard) throw new Error()
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    toastError(tr('Не удалось скопировать'))
    return false
  }
}
