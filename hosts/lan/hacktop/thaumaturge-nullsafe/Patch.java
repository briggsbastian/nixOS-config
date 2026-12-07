// Makes Thaumaturge's aspect indexer tolerate recipes whose assemble()
// returns null instead of ItemStack.EMPTY. See evolution2.nix for why.
//
// Every call to a method named `assemble` that returns an ItemStack, inside
// the given class files, is redirected to a static helper added to the same
// class. The helper makes the original call and turns null into
// ItemStack.EMPTY. The helper takes and returns exactly what the original call
// did, so the stack shape at each call site is unchanged and the class's
// existing stack map frames stay valid.
//
// Usage: java -cp asm.jar:. Patch <file.class>...   (rewrites in place)

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import org.objectweb.asm.ClassReader;
import org.objectweb.asm.ClassVisitor;
import org.objectweb.asm.ClassWriter;
import org.objectweb.asm.Label;
import org.objectweb.asm.MethodVisitor;
import org.objectweb.asm.Opcodes;
import org.objectweb.asm.Type;

public class Patch {
  static final String ITEM_STACK = "net/minecraft/world/item/ItemStack";

  record Site(int opcode, String owner, String desc, boolean itf, String helper) {}

  public static void main(String[] args) throws Exception {
    int total = 0;
    for (String a : args) {
      Path p = Path.of(a);
      ClassReader cr = new ClassReader(Files.readAllBytes(p));
      ClassWriter cw = new ClassWriter(cr, ClassWriter.COMPUTE_MAXS);
      List<Site> sites = new ArrayList<>();
      String[] self = new String[1];

      cr.accept(new ClassVisitor(Opcodes.ASM9, cw) {
        @Override
        public void visit(int v, int acc, String name, String sig, String sup, String[] itfs) {
          self[0] = name;
          super.visit(v, acc, name, sig, sup, itfs);
        }

        @Override
        public MethodVisitor visitMethod(int acc, String name, String desc, String sig, String[] ex) {
          MethodVisitor mv = super.visitMethod(acc, name, desc, sig, ex);
          return new MethodVisitor(Opcodes.ASM9, mv) {
            @Override
            public void visitMethodInsn(int op, String owner, String mname, String mdesc, boolean itf) {
              boolean instanceCall = op == Opcodes.INVOKEINTERFACE || op == Opcodes.INVOKEVIRTUAL;
              if (instanceCall && mname.equals("assemble")
                  && Type.getReturnType(mdesc).getInternalName().equals(ITEM_STACK)) {
                String helper = "thaumaturge$nullSafeAssemble" + sites.size();
                // receiver becomes the helper's first argument
                String hdesc = "(L" + owner + ";" + mdesc.substring(1);
                sites.add(new Site(op, owner, mdesc, itf, helper));
                super.visitMethodInsn(Opcodes.INVOKESTATIC, self[0], helper, hdesc,
                    (cr.getAccess() & Opcodes.ACC_INTERFACE) != 0);
                return;
              }
              super.visitMethodInsn(op, owner, mname, mdesc, itf);
            }
          };
        }

        @Override
        public void visitEnd() {
          for (Site s : sites) {
            String hdesc = "(L" + s.owner + ";" + s.desc.substring(1);
            MethodVisitor mv = cv.visitMethod(
                Opcodes.ACC_PRIVATE | Opcodes.ACC_STATIC | Opcodes.ACC_SYNTHETIC,
                s.helper, hdesc, null, null);
            mv.visitCode();
            Type[] argTypes = Type.getArgumentTypes(hdesc);
            int slot = 0;
            for (Type t : argTypes) {
              mv.visitVarInsn(t.getOpcode(Opcodes.ILOAD), slot);
              slot += t.getSize();
            }
            mv.visitMethodInsn(s.opcode, s.owner, "assemble", s.desc, s.itf);
            mv.visitInsn(Opcodes.DUP);
            Label isNull = new Label();
            mv.visitJumpInsn(Opcodes.IFNULL, isNull);
            mv.visitInsn(Opcodes.ARETURN);
            mv.visitLabel(isNull);
            Object[] locals = new Object[argTypes.length];
            for (int i = 0; i < argTypes.length; i++) {
              locals[i] = frameType(argTypes[i]);
            }
            mv.visitFrame(Opcodes.F_FULL, locals.length, locals, 1, new Object[] {ITEM_STACK});
            mv.visitInsn(Opcodes.POP);
            mv.visitFieldInsn(Opcodes.GETSTATIC, ITEM_STACK, "EMPTY", "L" + ITEM_STACK + ";");
            mv.visitInsn(Opcodes.ARETURN);
            mv.visitMaxs(0, 0);
            mv.visitEnd();
          }
          super.visitEnd();
        }
      }, 0);

      if (!sites.isEmpty()) {
        Files.write(p, cw.toByteArray());
        System.out.println(a + ": guarded " + sites.size() + " assemble call(s)");
        total += sites.size();
      }
    }
    if (total == 0) {
      System.err.println("no assemble() call sites found - has Thaumaturge changed?");
      System.exit(1);
    }
  }

  static Object frameType(Type t) {
    switch (t.getSort()) {
      case Type.BOOLEAN: case Type.BYTE: case Type.CHAR: case Type.SHORT: case Type.INT:
        return Opcodes.INTEGER;
      case Type.FLOAT: return Opcodes.FLOAT;
      case Type.LONG: return Opcodes.LONG;
      case Type.DOUBLE: return Opcodes.DOUBLE;
      default: return t.getInternalName();
    }
  }
}
