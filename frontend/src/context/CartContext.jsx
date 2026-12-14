import { createContext, useContext, useState } from 'react'

const CartContext = createContext(null)

const STORAGE_KEY = 'jes_cart'

// A cart line is identified by product AND size, never by product alone.
//
// Keying by `id` alone was a real bug once sizes existed: adding a dress in S
// and then in L found the same `id`, collapsed them into "dress x2" with no
// record of either size, and Maame Ama would ship two of one size.
//
// Products without sizes yield a stable `"5:"`, which is also what every cart
// saved to localStorage before sizes existed produces — so old carts keep
// working untouched. (CartPage separately flags a line whose product has SINCE
// gained sizes, because that one does need the customer to re-pick.)
export const lineKey = (i) => `${i.id}:${i.variant_id ?? ''}`

// What to show for a line — "Velvet Wrap Dress — M". Mirrors the backend's
// OrderItem.display_name so the cart, the receipt and the order page can't
// disagree about which size was bought.
export const lineName = (i) => (i.variant_label ? `${i.name} — ${i.variant_label}` : i.name)

function loadCart() {
  try { return JSON.parse(localStorage.getItem(STORAGE_KEY)) || [] } catch { return [] }
}

function saveCart(items) {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(items))
}

export function CartProvider({ children }) {
  const [cart, setCart] = useState(loadCart)

  // `variant` is the chosen size object ({id, label, ...}) or null/undefined for
  // a product without sizes. Only its id and label are stored — the quantity is
  // deliberately NOT, since stock changes while the cart sits in localStorage.
  const addToCart = (product, variant = null) => {
    const line = {
      ...product,
      variant_id:    variant?.id ?? null,
      variant_label: variant?.label ?? '',
      quantity:      1,
    }
    const key = lineKey(line)
    setCart(prev => {
      const existing = prev.find(i => lineKey(i) === key)
      const updated = existing
        ? prev.map(i => lineKey(i) === key ? { ...i, quantity: i.quantity + 1 } : i)
        : [...prev, line]
      saveCart(updated)
      return updated
    })
  }

  // Both take the composite KEY (from lineKey), not a product id — two sizes of
  // one product share an id, so an id could never address a single line.
  const removeFromCart = (key) => {
    setCart(prev => {
      const updated = prev.filter(i => lineKey(i) !== key)
      saveCart(updated)
      return updated
    })
  }

  const updateQty = (key, qty) => {
    if (qty < 1) return removeFromCart(key)
    setCart(prev => {
      const updated = prev.map(i => lineKey(i) === key ? { ...i, quantity: qty } : i)
      saveCart(updated)
      return updated
    })
  }

  const clearCart = () => {
    localStorage.removeItem(STORAGE_KEY)
    setCart([])
  }

  const cartCount = cart.reduce((sum, i) => sum + i.quantity, 0)

  return (
    <CartContext.Provider value={{ cart, addToCart, removeFromCart, updateQty, clearCart, cartCount }}>
      {children}
    </CartContext.Provider>
  )
}

export const useCart = () => useContext(CartContext)
